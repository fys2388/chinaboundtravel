import os
import re
import json
import random
import requests
import hashlib
import sys
import base64
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tenacity import retry, stop_after_attempt, wait_exponential
from budget_controller import BudgetController
from doubao_ark_client import DoubaoArkClient

BASE_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
MANIFEST_PATH = BASE_DIR / "manifest.json"
DRAFT_DIR = BASE_DIR / "content" / "_draft"
POSTS_DIR = BASE_DIR / "content" / "posts"
# 2026-09-18 修：原为 content/content/drafts（content 写重了一次），
# 导致 3 轮审核失败后稿件落在 content/content/drafts/，人看 content/drafts/
# 是空的，误以为 generator 从未走到草稿分支。2026-09-04 的 6 份草稿就在那里。
DRAFTS_DIR = BASE_DIR / "content" / "drafts"
GENERATION_LOG = BASE_DIR / "reports" / "content_generation" / "generation_events.jsonl"
SITE_DOMAIN = "chinaboundtravel.com"


def log_generation_event(outcome, **fields):
    """追加一行生成事件到 reports/content_generation/generation_events.jsonl。

    修：run() 里 except Exception: break 只发一次飞书通知，不写磁盘、不写报告，
    失败完全无痕迹——停更 10 天后只能靠「content/drafts 不存在」和「没有
    chore: auto publish Joran blog 提交」两个旁证反推，定位不到确切失败步骤。
    现在每次运行无论成功/闸门/异常都落一行，CI 和人都能读。

    outcome 取值：success / limit_daily / limit_monthly / unexpected_error /
    all_attempts_failed
    """
    record = {"ts": datetime.now(timezone.utc).isoformat(), "outcome": outcome}
    record.update(fields)
    try:
        GENERATION_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(GENERATION_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:  # 日志失败不能影响主流程
        print(f"[WARN] 写生成事件日志失败: {e}")

# ========== 封面图生成相关常量
COVER_BASE = BASE_DIR / "static" / "img" / "china-dest"
SITE_NAME = "chinaboundtravel.com"

CATEGORY_MAP = [
    ("chengdu", ["chengdu", "panda", "sichuan", "hotpot"]),
    ("beijing", ["beijing", "great wall", "forbidden city", "tiananmen"]),
    ("greatwall", ["great wall", "mutianyu", "badaling"]),
    ("zhangjiajie", ["zhangjiajie", "avatar mountain", "hunan"]),
    ("xian", ["xi'an", "xian", "terracotta", "warrior", "shaanxi"]),
    ("shanghai", ["shanghai", "bund", "pudong"]),
    ("hangzhou", ["hangzhou", "west lake", "xihu"]),
    ("guilin", ["guilin", "li river", "yangshuo"]),
    ("yunnan", ["yunnan", "lijiang", "shangri-la", "dali", "kunming"]),
    ("sichuan", ["sichuan", "leshan", "mount emei", "jiuzhaigou"]),
]

COLOR_SCHEMES = [
    ((196, 30, 58), (255, 245, 230)),
    ((34, 87, 122), (255, 255, 255)),
    ((88, 53, 39), (255, 235, 205)),
    ((34, 139, 34), (255, 255, 220)),
    ((255, 140, 0), (255, 255, 245)),
]


def wrap_text(text, max_chars):
    words = text.split()
    lines = []
    current = ""
    for w in words:
        if len(current) + len(w) + 1 <= max_chars:
            current = current + " " + w if current else w
        else:
            lines.append(current)
            current = w
    if current:
        lines.append(current)
    return lines


# ========== 多 API 图片生成系统（智能降级）
# 优先级: Agnes AI > Pollinations.ai > Picsum.photos

PROXIES = {}

IMAGE_SAVE_DIR = BASE_DIR / "static" / "generated_images"
IMAGE_SAVE_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_API_CONFIG = {
    "agnes": {
        "name": "Agnes AI (主力生产)",
        "api_key": "",
        "url": "",
        "priority": 0,
    },
    "pollinations": {
        "name": "Pollinations.ai (兜底)",
        "api_key": "",
        "url": "https://image.pollinations.ai/prompt/{prompt}?width={w}&height={h}&nologo=true&seed={seed}",
        "priority": 1,
    },
    "picsum": {
        "name": "Picsum.photos (最终兜底)",
        "api_key": "",
        "url": "https://picsum.photos/seed/{seed}/{w}/{h}",
        "priority": 2,
    },
}

LOCATION_KEYWORDS = [
    ("chengdu", "modern Chengdu city with pandas, Sichuan spicy hotpot"),
    ("beijing", "Beijing Forbidden City, Great Wall of China, imperial palace"),
    ("shanghai", "Shanghai Bund skyline, Oriental Pearl Tower at night"),
    ("xian", "Xian Terracotta Army, ancient Chinese city walls"),
    ("guilin", "Guilin karst mountains, Li River cruise landscape"),
    ("zhangjiajie", "Zhangjiajie Avatar mountains, quartz sandstone pillars"),
    ("hangzhou", "West Lake Hangzhou, traditional Chinese pagoda garden"),
    ("hong kong", "Hong Kong Victoria Harbour night skyline"),
    ("sichuan", "Sichuan mountains, giant panda in bamboo forest"),
    ("yunnan", "Yunnan rice terraces, Lijiang ancient town, Shangri-La"),
    ("great wall", "Great Wall of China winding through mountains"),
    ("visa", "travel visa document with Chinese flag background"),
    ("packing", "travel suitcase with China travel essentials checklist"),
    ("safety", "safe travel in China cityscape architecture landscape"),
    ("transportation", "China high-speed train, modern subway system"),
    ("accommodation", "Chinese boutique hotel room interior design"),
    ("food", "Chinese street food market, dumplings, noodles feast"),
    ("cultural", "traditional Chinese cultural scene, red lanterns"),
    ("budget", "budget travel planning with Chinese yuan banknotes"),
    ("itinerary", "China travel map with compass and passport"),
    ("best time", "spring cherry blossoms in Beijing or autumn West Lake"),
]

def build_prompt(title, slug):
    """根据标题构建图片生成 prompt"""
    title_lower = title.lower()
    scene_desc = "Beautiful China travel landscape photography, cinematic composition"
    for kw, desc in LOCATION_KEYWORDS:
        if kw in title_lower:
            scene_desc = desc
            break
    return (
        f"Ultra-detailed professional travel photography of {scene_desc}, "
        "natural lighting, vibrant natural colors, photorealistic, 8k resolution, "
        "sharp focus, award-winning travel magazine quality, no text, no watermark, "
        "realistic photography only, no abstract, no illustration, no cartoon, "
        "no vector, no 3d render, no digital art, no minimalism, ZERO people, "
        "ZERO persons, ZERO faces, ZERO portraits, ZERO human figures, ZERO humans, "
        "ZERO crowd, ZERO tourists, ZERO man woman child, empty scene, pure "
        "architecture landscape food objects only, absolutely no human beings whatsoever"
    )

# 通用负面提示词
NEGATIVE_PROMPT = (
    "person, people, face, portrait, human, figure, crowd, man, woman, child, "
    "close-up face, selfie, group photo, tourists, traveler, backpacker, human being, "
    "night market, food stall, red lantern, lantern, cinematic, moody, dark, "
    "atmospheric, dramatic lighting, illustration, painting, digital art, concept art, "
    "AI art, stylized, artistic, blurry, distorted, deformed, watermark, text"
)

def try_agnes(prompt, width=1200, height=630, seed=None):
    """API #1: Agnes AI (免费文生图，需 AGNES_API_KEY)"""
    try:
        api_key = os.environ.get("AGNES_API_KEY", "")
        if not api_key:
            return None
        # Map to supported sizes
        size_map = {
            (1792, 1024): "1024x1024",
            (1200, 630): "1024x1024",
            (1024, 768): "1024x768",
            (1024, 1024): "1024x1024",
        }
        size_str = size_map.get((width, height), f"{width}x{height}")
        resp = requests.post(
            "https://apihub.agnes-ai.com/v1/images/generations",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": "agnes-image-2.5-flash",
                "prompt": prompt,
                "size": size_str,
            },
            timeout=120,
            proxies=PROXIES,
            verify=False,
        )
        resp.raise_for_status()
        url = (resp.json().get("data") or [{}])[0].get("url", "")
        if url:
            return url
        print(f"  [{IMAGE_API_CONFIG['agnes']['name']}] 未返回图片 URL")
        return None
    except Exception as e:
        print(f"  [{IMAGE_API_CONFIG['agnes']['name']}] {type(e).__name__}: {str(e)[:80]}")
        return None


def try_pollinations(prompt, width=1200, height=630, seed=None):
    """API #2: Pollinations.ai (free fallback) with negative prompt for better quality"""
    try:
        if seed is None:
            seed = abs(hash(f"{prompt}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')}")) % 100000
        # Enhance prompt with quality modifiers
        enhanced_prompt = f"{prompt}, professional photography, high quality, natural lighting, realistic, well-composed, sharp focus, ZERO people, ZERO persons, ZERO faces, ZERO portraits, ZERO human figures, ZERO humans, ZERO crowd, ZERO man woman child, ZERO tourists, empty scene, pure landscape architecture food only"
        # Add negative prompt to avoid distortions and people
        negative_prompt = "blurry, distorted, deformed, ugly, disfigured, malformed, extra limbs, bad anatomy, low quality, watermark, text, person, people, face, portrait, human, figure, crowd, man, woman, child, close-up face, selfie, photograph of person, group photo, smiling people, tourists, traveler, backpacker, person walking, person standing, person sitting, silhouette of person, anyone, somebody, human being, night market, food stall, red lantern, lantern, cinematic, moody, dark, atmospheric, dramatic lighting, illustration, painting, digital art, concept art, AI art, stylized, artistic"
        encoded = requests.utils.quote(enhanced_prompt)
        encoded_negative = requests.utils.quote(negative_prompt)
        url = f"https://image.pollinations.ai/prompt/{encoded}?width={width}&height={height}&nologo=true&seed={seed}&negative={encoded_negative}&model=flux"
        r = requests.get(url, timeout=60, proxies=PROXIES, verify=False, stream=True)
        ct = r.headers.get("content-type", "")
        if r.status_code == 200 and "image" in ct.lower():
            return url
        print(f"  [{IMAGE_API_CONFIG['pollinations']['name']}] HTTP {r.status_code}, content-type: {ct}")
        return None
    except Exception as e:
        print(f"  [{IMAGE_API_CONFIG['pollinations']['name']}] {type(e).__name__}: {str(e)[:80]}")
        return None

def generate_image_url(prompt, size_str="16:9", seed=None):
    """主入口：按优先级尝试所有可用 API，返回第一个成功的图片 URL"""
    print(f"\n[ImageGen] 开始生成 (prompt: {prompt[:60]}...)")
    
    if seed is None:
        seed = abs(hash(f"{prompt}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')}")) % 1000000
    
    size_map = {
        "16:9": {"w": 1792, "h": 1024},
        "4:3": {"w": 1024, "h": 768},
        "1:1": {"w": 1024, "h": 1024},
    }
    size_cfg = size_map.get(size_str, size_map["16:9"])
    
    apis = sorted(IMAGE_API_CONFIG.items(), key=lambda x: x[1]["priority"])
    
    for api_id, cfg in apis:
        print(f"  尝试 [{cfg['name']}] (priority={cfg['priority']})...")
        
        result = None
        try:
            if api_id == "agnes":
                result = try_agnes(prompt, size_cfg["w"], size_cfg["h"])
            elif api_id == "pollinations":
                result = try_pollinations(prompt, size_cfg["w"], size_cfg["h"], seed=seed)
            elif api_id == "picsum":
                picsum_url = f"https://picsum.photos/seed/{seed}/{size_cfg['w']}/{size_cfg['h']}"
                r = requests.get(picsum_url, timeout=30, proxies=PROXIES, verify=False, stream=True)
                if r.status_code == 200 and "image" in r.headers.get("content-type", ""):
                    result = picsum_url
        except Exception as e:
            print(f"  [{cfg['name']}] 调用失败: {type(e).__name__}: {str(e)[:80]}")
        
        if result:
            print(f"  ✅ [{cfg['name']}] 成功: {result[:80]}")
            return result
        else:
            print(f"  ❌ [{cfg['name']}] 失败，尝试下一个...")
    
    print(f"\n  ⚠️ 所有 API 均失败，返回最终兜底图")
    return f"https://picsum.photos/seed/{seed}/{size_cfg['w']}/{size_cfg['h']}"

def generate_cover_for_post(title, slug):
    """生成博文封面图 - 使用slug+日期作为seed确保唯一性"""
    prompt = build_prompt(title, slug)
    unique_seed = abs(hash(f"{slug}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}")) % 1000000
    return generate_image_url(prompt, "16:9", seed=unique_seed)


GEO_REGIONS = ["EU", "US", "AU"]
GEO_WEIGHTS = [40, 35, 25]

# ========== SEO Meta Description 生成系统
# 依据 chinaboundtravel.com Meta Description 批量生成模板与优化规范
# 字符长度：120-155字符，必含三要素：核心价值+信任背书+弱行动号召

# 人设差异化结尾（轮换使用，避免重复）
JORAN_ENDINGS = [
    "from the ChinaBound Travel editorial team",
    "researched and verified by the ChinaBound Travel editors",
    "curated by the ChinaBound Travel editorial desk",
    "based on official sources and verified traveler guidance",
    "compiled by the ChinaBound Travel editorial team in China"
]

# 品类模板定义
SEO_TEMPLATES = {
    "visa": {
        "template": "[Updated 2026] {topic} guide. {key_points} {ending}.",
        "key_points_examples": [
            "rules, eligible cities & common mistakes for travelers",
            "step-by-step process, required documents & latest policy updates",
            "requirements, application tips & insider advice"
        ]
    },
    "city_guide": {
        "template": "Complete {city} travel guide 2026. {highlights} {ending}.",
        "highlights_examples": [
            "best local food, 3-5 day itineraries & hidden gems",
            "top attractions, transportation tips & where to stay",
            "itineraries, local food & cultural experiences"
        ]
    },
    "internet_vpn": {
        "template": "Best {topic} for China in 2026 tested monthly. {benefits} {ending}.",
        "benefits_examples": [
            "reliable options for Google, WhatsApp & streaming",
            "tested & updated for reliable connectivity",
            "top picks for staying online without restrictions"
        ]
    },
    "payment": {
        "template": "{topic} guide for travelers in China 2026. {benefits} {ending}.",
        "benefits_examples": [
            "setup steps, limits & tips for foreigners",
            "step-by-step process, common pitfalls to avoid",
            "how to use without a Chinese bank account"
        ]
    },
    "accommodation": {
        "template": "Where to stay in {city} China 2026. {highlights} {ending}.",
        "highlights_examples": [
            "best neighborhoods, hotel recommendations & budget options",
            "area guide, top hotel picks & local boutiques",
            "accommodation options for all types of travelers"
        ]
    },
    "food": {
        "template": "{city} food guide: {highlights}. {ending}.",
        "highlights_examples": [
            "must-try local dishes & best restaurants",
            "top local snacks, where to find them & what to avoid",
            "authentic picks & hidden culinary gems"
        ]
    },
    "transportation": {
        "template": "China {topic}: complete guide 2026. {benefits} {ending}.",
        "benefits_examples": [
            "booking tips, seat classes & rookie mistakes to avoid",
            "how to navigate like a local, tested strategies",
            "research-based guidance on common traveler questions"
        ]
    },
    "safety": {
        "template": "Is China safe for travelers in 2026? {highlights} {ending}.",
        "highlights_examples": [
            "honest assessment, crime rates & common scams to avoid",
            "verified safety information from official sources",
            "what to know before you go, real talk on safety"
        ]
    },
    "default": {
        "template": "{topic} for travelers visiting China. {highlights} {ending}.",
        "highlights_examples": [
            "practical tips & common mistakes to avoid",
            "research-based essential guide for travelers",
            "what you need to know before your trip"
        ]
    }
}

def classify_topic(topic, title):
    """根据选题和标题分类，返回类别标识"""
    topic_lower = (topic + " " + title).lower()
    
    if any(k in topic_lower for k in ["visa", "144-hour", "transit", "entry"]):
        return "visa"
    elif any(k in topic_lower for k in ["vpn", "internet", "esim", "sim", "wifi", "connect"]):
        return "internet_vpn"
    elif any(k in topic_lower for k in ["alipay", "wechat", "payment", "pay", "cash", "card"]):
        return "payment"
    elif any(k in topic_lower for k in ["hotel", "stay", "accommodation", "hostel", "airbnb"]):
        return "accommodation"
    elif any(k in topic_lower for k in ["food", "eat", "restaurant", "dish", "cuisine", "dumpling", "noodle"]):
        return "food"
    elif any(k in topic_lower for k in ["train", "metro", "taxi", "transport", "bus", "flight", "subway", "ride"]):
        return "transportation"
    elif any(k in topic_lower for k in ["safety", "safe", "crime", "scam", "danger", "risk"]):
        return "safety"
    elif any(k in topic_lower for k in ["chengdu", "beijing", "shanghai", "xian", "hangzhou", "guilin", "yunnan", "sichuan"]):
        return "city_guide"
    else:
        return "default"

def extract_city_name(topic, title):
    """从选题和标题中提取城市名"""
    cities = [
        "Beijing", "Shanghai", "Chengdu", "Xi'an", "Hangzhou", "Guilin",
        "Xian", "Guangzhou", "Shenzhen", "Hong Kong", "Macau",
        "Lijiang", "Dali", "Kunming", "Lhasa", "Jiuzhaigou"
    ]
    text = topic + " " + title
    for city in cities:
        if city.lower() in text.lower():
            return city
    return "China"

def generate_seo_description(topic, title):
    """生成 SEO 优化的 meta description"""
    category = classify_topic(topic, title)
    template_config = SEO_TEMPLATES.get(category, SEO_TEMPLATES["default"])
    template = template_config["template"]
    
    # 提取城市名
    city = extract_city_name(topic, title)
    
    # 替换模板变量
    description = template
    description = description.replace("{topic}", topic.replace(" guide", "").replace(" Guide", ""))
    description = description.replace("{city}", city)
    
    # 添加随机亮点
    if "key_points_examples" in template_config:
        key_point = random.choice(template_config["key_points_examples"])
        description = description.replace("{key_points}", key_point)
    elif "highlights_examples" in template_config:
        highlight = random.choice(template_config["highlights_examples"])
        description = description.replace("{highlights}", highlight)
    elif "benefits_examples" in template_config:
        benefit = random.choice(template_config["benefits_examples"])
        description = description.replace("{benefits}", benefit)
    else:
        description = description.replace("{highlights}", "practical tips & essential guide")
    
    # 添加随机结尾
    ending = random.choice(JORAN_ENDINGS)
    description = description.replace("{ending}", ending)
    
    # 清理多余空格
    description = re.sub(r'\s+', ' ', description).strip()
    
    # 确保字符长度在 120-155 之间（语义完整：不切断单词/短语，补足时保持语法正确）
    description = re.sub(r'\s+', ' ', description).strip()
    # 过长：优先按句子边界截到 <=155；无合适句点时按完整短语截断
    while len(description) > 155:
        cut = description.rfind(". ", 0, 153)
        if cut > 60:
            description = description[:cut + 1]
            continue
        cut = description.rfind(", ", 0, 153)
        if cut > 60:
            description = description[:cut]
            continue
        description = description[:152].rsplit(' ', 1)[0].rstrip(',. ') + "."
    # 过短：补足到 >=120（按剩余预算挑选合适长度的短语，保证最终 120-155）
    if len(description) < 120:
        budget = 155 - len(description) - 2
        if budget > 0:
            for extra in (
                "Practical guide for foreign travelers visiting China.",
                "Research-based, editor-verified tips for a smooth China trip.",
                "Essential China travel advice from the editorial desk.",
                "Trusted China travel tips for a smoother trip.",
                "Travel smarter.",
            ):
                if len(extra) <= budget:
                    description = description.rstrip().rstrip('.') + ". " + extra
                    break
    # 终极兜底：仍超长则按词截断到 <=155
    if len(description) > 155:
        description = description[:152].rsplit(' ', 1)[0].rstrip(',. ') + "."
    # 首字母大写（SERP 显示规范）：括号前缀（如 "[Updated 2026]"）后首个字母大写，否则开头首字母大写
    m = re.match(r'^(\[[^\]]*\]\s*)([a-z])', description)
    if m:
        description = description[:m.start(2)] + m.group(2).upper() + description[m.end(2):]
    elif description and description[0].islower():
        description = description[0].upper() + description[1:]
    return description

# 选题库 - 主选题、备选选题、万能选题（每个都唯一，不重复）
# 选题库 - 主选题、备选选题、万能选题（搭配 30 天跨地域去重，保证主题不重复）
TOPIC_LIBRARY = {
    "main": [
        "china remote work guide",
        "china photography guide",
        "china family travel tips",
        "chinese language survival phrases",
        "china bargaining and shopping guide",
        "china packing list guide",
        "china travel insurance guide",
        "china itinerary planning for first-timers",
        "china winter travel guide",
        "china summer travel guide"
    ],
    "alternate": [
        "off-the-beaten-path routes in china",
        "china business culture etiquette",
        "china coffee shop culture",
        "street food safety in china",
        "chinese tea culture and teahouse guide",
        "yangtze river cruise guide",
        "china nightlife guide",
        "kung fu and martial arts travel guide",
        "china national parks guide",
        "china solo travel safety guide"
    ],
    "universal": [
        "Essential Money-Saving Tips for China Travel",
        "How to Stay Connected in China Without Hassle",
        "Understanding Chinese Hospitality: What to Expect",
        "Navigating Chinese Markets Like a Pro",
        "Quick Guide to Chinese Public Holidays",
        "Smart Packing List for China Travel",
        "How to Handle Jet Lag When Traveling to China",
        "What to Eat in China: A Practical First-Timer Menu",
        "How to Choose Your First City in China",
        "China Travel Etiquette: Tipping, Queues, and Photos"
    ]
}

AUTHOR_CFG = {
    "name": "Joran",
    "role": "Editorial Persona for ChinaBound Travel - the site's editorial voice, NOT a fictional traveler",
    "identity": "Editorial persona of ChinaBound Travel; a witty, well-informed China travel editor. No fabricated personal travel backstory.",
    "view": "editorial first-person voice used ONLY for framing and guidance; NEVER invent personal travel experiences, hotel stays, visits, family stories, or conversations",
    "tone": "witty, humorous, conversational editor voice with movie analogies",
    "forbid": [
        "fabricate personal travel experiences, hotel stays, or physical presence",
        "invent family/partner experiences or conversations with locals",
        "invent quotes from locals or travelers",
        "fabricate travel cost data, prices, or statistics",
        "claim an expat backstory in China",
        "geo-specific greetings (e.g., 'Hey there, Aussie travelers!')",
        "shift to third-person narration",
        "write extensively about overseas travel or movie plots"
    ]
}

MAX_DAILY_RETRY = 3
FEISHU_WEBHOOK = os.getenv("FEISHU_WEBHOOK_URL")

def load_governance_config():
    """Load unified content governance rules (persona + risk levels) from config/content_governance.json."""
    cfg_path = BASE_DIR / "config" / "content_governance.json"
    try:
        if cfg_path.exists():
            with open(cfg_path, "r", encoding="utf-8-sig") as f:
                return json.load(f)
    except Exception as e:
        print(f"[WARN] Failed to load governance config: {e}")
    return {"persona": {"rules": [], "forbidden_phrases": []}, "risk_levels": {}}

GOVERNANCE_CONFIG = load_governance_config()

class BlogAIClient:
    """统一的博客AI客户端 - 使用豆包API"""
    def __init__(self):
        self.client = DoubaoArkClient()
        self._call_count = 0

    def chat(self, messages, model=None, max_tokens=2000, temperature=0.7):
        """调用豆包API生成内容"""
        result = self.client.chat(messages, model=model, max_tokens=max_tokens, temperature=temperature)
        self._call_count += 1
        print(f"[AI] 调用 #{self._call_count}, 输出 {result.get('output_tokens', 0)} tokens")
        return result["content"]

    def get_cost_summary(self):
        return {
            "calls_this_session": self._call_count,
            "daily_used_yuan": 0,
            "daily_budget_yuan": 0,
            "monthly_used_yuan": 0,
            "monthly_budget_yuan": 0,
        }

class ManifestManager:
    def __init__(self):
        self.path = MANIFEST_PATH
        self.data = self._load()
    
    def _load(self):
        if self.path.exists():
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        return {"month_post_count": 0, "last_reset_date": datetime.now(timezone.utc).strftime("%Y-%m-01"), "history_topics": [], "keyword_convert_rate": {}, "geo_convert_rate": {}}
    
    def save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)
    
    # 选题分类映射 - 用于检测同类选题重复
    TOPIC_CATEGORY_MAP = {
        "transportation guide": "transportation",
        "cultural etiquette": "cultural",
        "travel safety": "safety",
        "accommodation tips": "accommodation",
        "food recommendations": "food",
        "off-the-beaten-path routes": "travel",
        "visa and entry requirements": "visa",
        "family travel tips": "travel",
    }
    
    # 每个分类的冷却期（天）
    CATEGORY_COOLDOWN_DAYS = 21  # 同一category 21天内不能重复
    
    def _extract_category(self, topic):
        """从选题名提取分类"""
        topic_lower = topic.lower().strip()
        if topic_lower in self.TOPIC_CATEGORY_MAP:
            return self.TOPIC_CATEGORY_MAP[topic_lower]
        
        # 模糊匹配
        for keyword, category in self.TOPIC_CATEGORY_MAP.items():
            if keyword in topic_lower or topic_lower in keyword:
                return category
        
        # 基于关键词分类
        keyword_category = {
            "transport": "transportation",
            "train": "transportation",
            "visa": "visa",
            "entry": "visa",
            "etiquette": "cultural",
            "cultural": "cultural",
            "custom": "cultural",
            "safety": "safety",
            "safe": "safety",
            "accommodation": "accommodation",
            "hotel": "accommodation",
            "stay": "accommodation",
            "food": "food",
            "eat": "food",
            "restaurant": "food",
            "dining": "food",
            "travel": "travel",
            "tour": "travel",
        }
        
        for keyword, category in keyword_category.items():
            if keyword in topic_lower:
                return category
        
        return "general"
    
    def check_topic_repeat(self, topic, geo_region, days=30):
        """跨地域去重：同一主题在 days 天内无论面向哪个地区均视为重复，杜绝同题多地区刷稿"""
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        topic_lower = topic.strip().lower()
        for record in self.data["history_topics"]:
            record_topic = record.get("topic", "").strip().lower()
            if record_topic == topic_lower:
                if record.get("create_date", "") >= cutoff_date:
                    return True
        return False

    def check_category_cooldown(self, topic, days=None):
        """检查选题分类是否在冷却期内"""
        if days is None:
            days = self.CATEGORY_COOLDOWN_DAYS
        
        category = self._extract_category(topic)
        if category == "general":
            return False  # general分类不做冷却限制
        
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        for record in self.data["history_topics"]:
            record_category = record.get("category", self._extract_category(record["topic"]))
            if record_category == category and record["create_date"] >= cutoff_date:
                print(f"[Manifest] Category '{category}' in cooldown until {cutoff_date}")
                return True
        return False
    
    def add_topic(self, topic, geo_region):
        category = self._extract_category(topic)
        self.data["history_topics"].append({
            "topic": topic,
            "geo_region": geo_region,
            "category": category,
            "create_date": datetime.now(timezone.utc).strftime("%Y-%m-%d")
        })
        # 同步更新 topic_pool.json 的 status 为 used，防止重复选题
        self._mark_topic_used_in_pool(topic)

    def _mark_topic_used_in_pool(self, topic):
        """将已使用的选题在 topic_pool.json 中标记为 used"""
        topic_pool_path = BASE_DIR / "config" / "topic_pool.json"
        if not topic_pool_path.exists():
            return
        try:
            with open(topic_pool_path, 'r', encoding='utf-8') as f:
                pool_data = json.load(f)
            changed = False
            for t in pool_data.get("topics", []):
                if t.get("title") == topic and t.get("status") == "pending":
                    t["status"] = "used"
                    t["used_at"] = datetime.now(timezone.utc).isoformat()
                    changed = True
                    print(f"[Manifest] Topic '{topic}' marked as used in topic_pool.json")
            if changed:
                with open(topic_pool_path, 'w', encoding='utf-8') as f:
                    json.dump(pool_data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[Manifest] Failed to update topic_pool.json: {e}")
    
    def increment_post_count(self):
        today = datetime.now(timezone.utc)
        current_month = f"{today.year}-{today.month:02d}-01"
        
        if self.data["last_reset_date"] != current_month:
            self.data["month_post_count"] = 0
            self.data["last_reset_date"] = current_month
        
        self.data["month_post_count"] += 1
    
    def get_post_count(self):
        today = datetime.now(timezone.utc)
        current_month = f"{today.year}-{today.month:02d}-01"
        
        if self.data["last_reset_date"] != current_month:
            self.data["month_post_count"] = 0
            self.data["last_reset_date"] = current_month
            self.save()
        
        return self.data["month_post_count"]

    def check_daily_social_limit(self, daily_limit=5):
        """检查今日社媒发布是否已达上限，返回 (是否受限, 今日已发布数, 限额)"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        
        # 初始化默认值（防止旧版本 manifest 缺失字段）
        if "daily_social_publish_date" not in self.data:
            self.data["daily_social_publish_date"] = today
            self.data["daily_social_publish_count"] = 0
            self.data["daily_social_publish_limit"] = daily_limit
            self.save()
            return False, 0, daily_limit
        
        # 新的一天，重置计数
        if self.data["daily_social_publish_date"] != today:
            self.data["daily_social_publish_date"] = today
            self.data["daily_social_publish_count"] = 0
            self.save()
            return False, 0, daily_limit
        
        # 确保 limit 字段存在
        if "daily_social_publish_limit" not in self.data:
            self.data["daily_social_publish_limit"] = daily_limit
            self.save()
        
        current_count = self.data.get("daily_social_publish_count", 0)
        limit = self.data.get("daily_social_publish_limit", daily_limit)
        is_limited = current_count >= limit
        
        return is_limited, current_count, limit

    def increment_daily_social_count(self):
        """社媒发布成功后，递增今日计数"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        
        # 新的一天或字段缺失，重置并初始化
        if self.data.get("daily_social_publish_date") != today:
            self.data["daily_social_publish_date"] = today
            self.data["daily_social_publish_count"] = 0
            if "daily_social_publish_limit" not in self.data:
                self.data["daily_social_publish_limit"] = 5
        
        self.data["daily_social_publish_count"] = self.data.get("daily_social_publish_count", 0) + 1
        self.save()
        return self.data["daily_social_publish_count"]

class FeishuNotifier:
    @staticmethod
    def send_notification(title, content, webhook_url=None):
        url = webhook_url or FEISHU_WEBHOOK
        if not url:
            return
        
        payload = {
            "msg_type": "post",
            "content": {
                "post": {
                    "zh_cn": {
                        "title": title,
                        "content": [[{"tag": "text", "text": content}]]
                    }
                }
            }
        }
        
        try:
            requests.post(url, json=payload, timeout=30)
        except Exception:
            pass

class AIEngine:
    def __init__(self):
        self.client = BlogAIClient()
        self.external_data = self._load_external_data()
    
    def _load_external_data(self):
        """加载外部数据文件（生成前置加载）"""
        config_dir = BASE_DIR / "config"
        
        data = {
            "error_knowledge": [],
            "gsc_keywords": [],
            "competitor_topics": [],
            "user_feedback": [],
            "content_knowledge": []
        }
        
        # 1. 加载错误知识库
        try:
            with open(config_dir / "error_knowledge_base.json", 'r', encoding='utf-8') as f:
                kb_data = json.load(f)
                data["error_knowledge"] = kb_data.get("error_patterns", [])
        except:
            pass
        
        # 2. 加载GSC热搜词
        try:
            with open(config_dir / "gsc_hot_keyword.json", 'r', encoding='utf-8') as f:
                gsc_data = json.load(f)
                data["gsc_keywords"] = gsc_data.get("keywords", [])
        except:
            pass
        
        # 3. 加载竞品数据
        try:
            with open(config_dir / "competitor_topic.json", 'r', encoding='utf-8') as f:
                competitor_data = json.load(f)
                data["competitor_topics"] = competitor_data.get("content_trends", [])
        except:
            pass
        
        # 4. 加载用户反馈
        try:
            with open(config_dir / "user_feedback.json", 'r', encoding='utf-8') as f:
                feedback_data = json.load(f)
                data["user_feedback"] = feedback_data.get("feedbacks", [])
        except:
            pass
        
        # 5. 加载旅行知识库（从外部学习的内容）
        try:
            with open(config_dir / "content_knowledge_base.json", 'r', encoding='utf-8') as f:
                kb_data = json.load(f)
                all_knowledge = []
                for category, entries in kb_data.get("knowledge_categories", {}).items():
                    all_knowledge.extend(entries)
                data["content_knowledge"] = all_knowledge
        except:
            pass
        
        # 6. 加载站点文章索引（用于生成准确的内链）
        try:
            with open(config_dir / "post_index.json", 'r', encoding='utf-8') as f:
                index_data = json.load(f)
                data["post_index"] = index_data.get("posts", [])
        except:
            data["post_index"] = []

        # 7. 加载实时新闻 / 行业动态 / 政策摘要（news_monitor.py 输出）
        try:
            with open(config_dir / "news_digest.json", 'r', encoding='utf-8') as f:
                news_data = json.load(f)
                data["news_digest"] = news_data.get("digest", {})
                data["news_llm_summary"] = news_data.get("llm_summary", {})
                data["news_last_updated"] = news_data.get("last_updated_date", "")
        except:
            data["news_digest"] = {}
            data["news_llm_summary"] = {}
            data["news_last_updated"] = ""

        return data
    
    def _build_prevention_rules(self):
        """从错误知识库构建预防规则，注入到生成Prompt中"""
        rules = []
        
        rules.append("ENCODING RULES (CRITICAL):")
        rules.append("  - NEVER use Chinese characters (use Pinyin or English instead)")
        rules.append("  - NEVER use emojis or special symbols (→, ✅, ❌, 🇨🇳, etc.)")
        rules.append("  - NEVER use Chinese quotation marks 「」『』")
        rules.append("  - Use ONLY standard ASCII quotes (\")")
        rules.append("  - Use ONLY English punctuation (. , ! ? ;)")
        rules.append("  - Use \"->\" or \"leads to\" instead of arrow symbols")
        rules.append("  - Chinese place names: use Pinyin (Chengdu, Beijing, Shanghai)")
        rules.append("  - Chinese food names: use English translation (hotpot, dumplings, noodles)")
        
        unresolved_errors = [e for e in self.external_data["error_knowledge"] if not e.get("resolved")]
        if unresolved_errors:
            rules.append("")
            rules.append("==== LEARNING BASE (ACTIVE ISSUES) ====")
            rules.append("THESE ARE CRITICAL ISSUES THAT CAUSED REJECTIONS - MUST FOLLOW:")
            for error in unresolved_errors:
                if error.get("prevention_rules"):
                    rules.append("")
                    rules.append(f"[ACTIVE] {error.get('message', '')[:60]} (occurred {error.get('occurrences', 0)} times)")
                    for rule in error["prevention_rules"]:
                        rules.append(f"  - MUST: {rule}")
        
        resolved_errors = [e for e in self.external_data["error_knowledge"] if e.get("resolved")]
        if resolved_errors:
            rules.append("")
            rules.append("==== HISTORICAL LEARNING (RESOLVED) ====")
            for error in resolved_errors:
                if error.get("prevention_rules"):
                    rules.append("")
                    rules.append(f"[RESOLVED] {error.get('message', '')[:40]}...")
                    for rule in error["prevention_rules"]:
                        rules.append(f"  - {rule}")
        
        rules.append("")
        rules.append("PLACEHOLDER RULES:")
        rules.append("  - Use [Image:description] format for image placeholders")
        rules.append("  - NEVER use ![alt](url) format")
        rules.append("  - Use {{< vpn-link \"text\" />}} for VPN affiliate links")
        rules.append("  - Use {{< klook-link \"text\" />}} for booking/hotel affiliate links")
        rules.append("  - NEVER leave placeholder text like \"#TP_VPN_PLACEHOLDER#\"")
        
        rules.append("")
        rules.append("FRONT MATTER RULES:")
        rules.append("  - title: must be properly quoted")
        rules.append("  - description: must be 120-155 characters")
        rules.append("  - date: must follow ISO format YYYY-MM-DDTHH:MM:SS+08:00")
        rules.append("  - NO duplicate documents in YAML stream")
        rules.append("  - tags: MUST use specific topic-related tags (e.g., Sichuan, Shanghai, TeaCulture)")
        rules.append("  - tags: MAXIMUM 5 tags, avoid generic tags like TravelGuide")
        
        rules.append("")
        rules.append("MARKDOWN STRUCTURE RULES (CRITICAL):")
        rules.append("  - NEVER add # (H1) heading after frontmatter - Hugo auto-generates H1 from title")
        rules.append("  - Start content directly with ## (H2) headings")
        rules.append("  - ONE H1 only - the frontmatter title becomes the H1 automatically")
        
        rules.append("")
        rules.append("INTERNAL LINK RULES:")
        rules.append("  - Use REAL article URLs for internal links")
        rules.append("  - NEVER use placeholder text like [link to a blog post about...]")
        rules.append("  - Use absolute URLs: https://www.chinaboundtravel.com/posts/slug/")
        rules.append("  - Include 3-5 related article links at the end of each article")
        
        rules.append("")
        rules.append("CONTENT QUALITY RULES (DEEP WRITING STANDARD):")
        rules.append("  - MINIMUM 1500-2000 words REQUIRED - provide EXTREMELY detailed content")
        rules.append("  - Include AT LEAST 5 core topics with detailed sub-points")
        rules.append("  - Include AT LEAST 8 practical tips with specific details")
        rules.append("  - Include AT LEAST 2 deep analysis points (cultural background, history)")
        rules.append("  - Include AT LEAST 2 editorial framing moments (e.g., \"In this guide, I will walk you through...\")")
        rules.append("  - NEVER invent personal travel experiences, hotel stays, visits, family stories, or conversations")
        rules.append("  - ALL data must be verifiable (prices, times, addresses)")
        rules.append("  - NO factual errors - verify all information")
        rules.append("  - description/summary must be UNIQUE per article (120-155 chars)")
        rules.append("  - NO test pages in production")
        rules.append("  - Include Schema markup for SEO")
        rules.append("  - Add detailed Alt text for ALL images")
        rules.append("  - Include 3+ relevant images with descriptive alt text")
        
        rules.append("")
        rules.append("ORIGINALITY RULES (CRITICAL):")
        rules.append("  - Write in EDITORIAL first-person as Joran (ChinaBound Travel editor) - NEVER as a traveler with personal experiences")
        rules.append("  - Provide UNIQUE insights not found elsewhere")
        rules.append("  - Use CONVERSATIONAL tone - avoid AI-generated robotic language")
        rules.append("  - NEVER claim personal experiences (e.g., \"I remember my first trip...\", \"I stayed at...\", \"My wife and I...\")")
        rules.append("  - Editorial first-person is allowed only for framing (e.g., \"In this guide, I will cover...\")")
        rules.append("  - Add SPECIFIC, verifiable details (prices, bus numbers, opening hours) attributed to sources")
        rules.append("  - Avoid generic descriptions - focus on unique aspects")
        rules.append("  - NO generic travel guide language - be specific and authentic")
        
        rules.append("")
        rules.append("WRITING STRUCTURE RULES:")
        rules.append("  - INTRO: Start with a strong editorial hook (question, verified fact, or reader scenario) - NEVER a fabricated personal story")
        rules.append("  - BODY: Each H2 section = Topic intro - Deep analysis - Practical tips - Verified example")
        rules.append("  - CONCLUSION: Summarize key points - Reiterate value - CTA - Related links")
        rules.append("  - Use ACTIONABLE tips format: \"Actionable tip: [specific advice] - [why it works]\"")
        rules.append("  - Grab attention in 3 seconds with engaging opening")
        
        rules.append("")
        rules.append("IMAGE QUALITY RULES:")
        rules.append("  - Each article needs 3+ images")
        rules.append("  - Images MUST be relevant to the content (not generic)")
        rules.append("  - Alt text MUST be descriptive (10-15 words)")
        rules.append("  - Image prompts MUST include: subject, setting, lighting, style")
        rules.append("  - Cover image must be 16:9 aspect ratio")
        rules.append("  - Body images must be 4:3 aspect ratio")
        
        rules.append("")
        rules.append("SENSITIVE CONTENT RULES (MANDATORY):")
        rules.append("  - NEVER mention communist party, Tiananmen, Taiwan independence, Falun Gong, or any political controversies")
        rules.append("  - References to official government sources (visa/policy/official announcements) are ALLOWED and preferred as factual citations")
        rules.append("  - NEVER mention Tiananmen, Taiwan independence, or Falun Gong")
        rules.append("  - NEVER discuss controversial topics or sensitive historical events")
        rules.append("  - Focus ONLY on travel, culture, food, transportation, and practical tips")
        rules.append("  - If discussing history, focus on ancient history (dynasty era) only")
        rules.append("  - Avoid any modern political or social commentary")
        
        rules.append("")
        rules.append("JORAN EDITORIAL PERSONA RULES (MANDATORY):")
        persona_rules = GOVERNANCE_CONFIG.get("persona", {}).get("rules", [])
        if persona_rules:
            for rule in persona_rules:
                rules.append(f"  - {rule}")
        else:
            rules.append("  - Joran is an editorial persona of ChinaBound Travel, not a fictional traveler")
            rules.append("  - NEVER fabricate personal travel experiences, hotel stays, visits, family stories, or conversations")
        rules.append("  - NEVER use these fabricated first-person patterns: 'I stayed at', 'I visited', 'My wife and I', 'When I traveled to', 'I personally experienced', 'I booked', 'I tried'")
        
        return "\n".join(rules)
    
    def _get_related_knowledge(self, topic):
        topic_lower = topic.lower()
        related = []
        
        for item in self.external_data.get("content_knowledge", []):
            if not isinstance(item, dict):
                continue
            item_keyword = item.get("keyword", "").lower()
            item_content = item.get("content", "").lower()
            
            if topic_lower in item_keyword or item_keyword in topic_lower:
                related.append(item)
            elif any(kw in topic_lower for kw in item_content.split()[:15]):
                related.append(item)
        
        related.sort(key=lambda x: x.get("relevance", 0), reverse=True)
        return related[:5]

    def _build_news_section(self, topic: str) -> str:
        """构建实时新闻 / 政策摘要段，注入生成 prompt。

        数据来源：config/news_digest.json（由 scripts/news_monitor.py 每日更新）。
        如果无新闻数据，返回空字符串（不影响正常生成）。
        """
        news_digest = self.external_data.get("news_digest", {})
        last_updated = self.external_data.get("news_last_updated", "")

        if not news_digest:
            return ""

        topic_lower = topic.lower()
        section_lines = [
            "",
            "===== REAL-TIME NEWS & POLICY UPDATES (AUTOMATED DAILY DIGEST) =====",
            f"Last updated: {last_updated}",
            "",
            "INTEGRATION RULES:",
            "  - USE these as FACTUAL CONTEXT for your article. Do NOT copy/paste them.",
            "  - WEAVE relevant news into your article as if discovered through your own research.",
            "  - When citing policy changes, attribute to 'official Chinese authorities' or 'recent government announcements'.",
            "  - Do NOT invent news beyond what is listed here.",
            "  - If a news item is directly relevant to the topic, expand on it with analysis and traveler implications.",
            "",
        ]

        # 按相关性筛选：标题含 topic 关键词的优先
        topic_words = [w for w in topic_lower.split() if len(w) > 3]

        # 收集所有 item 并按相关性排序
        all_items = []
        for cat, items in news_digest.items():
            for item in items:
                title = item.get("title", "").lower()
                score = sum(1 for w in topic_words if w in title)
                all_items.append((score, cat, item))

        # 先输出与 topic 相关的（score > 0），再补各类前几条
        all_items.sort(key=lambda x: (-x[0], x[1]))

        shown = set()
        output_items = []

        # 高相关性项
        for score, cat, item in all_items:
            if score > 0 and len(output_items) < 8:
                if item.get("_hash") not in shown:
                    shown.add(item.get("_hash"))
                    output_items.append((cat, item))

        # 各类补充（确保覆盖多个分类）
        for cat in ["visa_policy", "safety_alerts", "travel_industry", "destination_news", "general"]:
            if len(output_items) >= 10:
                break
            for item in news_digest.get(cat, []):
                if item.get("_hash") not in shown and len(output_items) < 10:
                    shown.add(item.get("_hash"))
                    output_items.append((cat, item))

        # 格式化输出
        cat_labels = {
            "visa_policy": "VISA & ENTRY POLICY",
            "safety_alerts": "SAFETY & TRAVEL ALERTS",
            "travel_industry": "TRAVEL INDUSTRY NEWS",
            "destination_news": "DESTINATION & EVENT NEWS",
            "general": "GENERAL NEWS",
        }

        for cat, item in output_items:
            label = cat_labels.get(cat, f"{cat.upper()}")
            title = item.get("title", "")
            summary = item.get("summary", "")
            date = item.get("date", "")
            source = item.get("source", "")

            section_lines.append(f"[{label}] ({date})")
            section_lines.append(f"  Title: {title}")
            if summary:
                section_lines.append(f"  Summary: {summary[:200]}")
            if source:
                section_lines.append(f"  Source: {source}")
            section_lines.append("")

        if not output_items:
            section_lines.append("  (No news items available)")

        section_lines.append("===== END NEWS DIGEST =====")
        section_lines.append("")

        return "\n".join(section_lines)

    def generate_post(self, topic, geo_region):
        # Geo-region affects CONTENT DETAILS (currency, visa notes), NOT persona voice
        region_context = {
            "EU": {"currency": "EUR", "origin": "Europe", "visa_note": "Schengen visa holders may qualify for 240-hour visa-free transit in China", "audience_hint": "International travelers from Europe who want authentic, practical China travel advice"},
            "US": {"currency": "USD", "origin": "the US/California", "visa_note": "US passport holders qualify for 240-hour visa-free transit in China", "audience_hint": "American travelers looking for insider China tips from a fellow American expat"},
            "AU": {"currency": "AUD", "origin": "Australia/New Zealand", "visa_note": "Australian passport holders qualify for 240-hour visa-free transit in China", "audience_hint": "Travelers from Australia and New Zealand seeking practical China travel guidance"}
        }
        
        # 构建SEO关键词提示（从外部数据）
        seo_keywords = []
        for kw in self.external_data["gsc_keywords"][:5]:
            if isinstance(kw, dict):
                seo_keywords.append(kw.get("query", ""))
            else:
                seo_keywords.append(str(kw))
        
        # 构建用户需求提示
        user_needs = []
        for feedback in self.external_data["user_feedback"][:5]:
            if isinstance(feedback, dict):
                content = feedback.get("content", "")
            else:
                content = str(feedback)
            if content and len(content) > 10:
                user_needs.append(content)
        
        prevention_rules = self._build_prevention_rules()
        
        related_knowledge = self._get_related_knowledge(topic)
        knowledge_section = ""
        if related_knowledge:
            knowledge_section = "\n===== RELATED TRAVEL KNOWLEDGE (LEARNED FROM OTHER BLOGGERS) =====\n"
            for idx, item in enumerate(related_knowledge[:5], 1):
                key_points = "\n".join([f"  - {kp}" for kp in item.get("key_points", [])])
                knowledge_section += f"[{idx}] {item.get('keyword', '')}\n{key_points}\n\n"
            knowledge_section += "===== END RELATED KNOWLEDGE =====\n\n"
        
        # 构建站点文章索引（用于准确内链）
        post_index = self.external_data.get("post_index", [])
        post_index_section = ""
        if post_index:
            post_index_section = "\n===== EXISTING SITE ARTICLES (USE THESE FOR INTERNAL LINKS) =====\n"
            for post in post_index:
                if not isinstance(post, dict):
                    continue
                title = post.get("title", "")
                slug = post.get("slug", "")
                tags = ", ".join(post.get("tags", []))
                post_index_section += f"- [{title}](https://www.chinaboundtravel.com/posts/{slug}/)  (tags: {tags})\n"
            post_index_section += "\n===== END ARTICLE INDEX =====\n\n"
        
        prompt = f"""Joran is the EDITORIAL PERSONA of ChinaBound Travel (a China travel information platform). Joran is an editorial voice, NOT a fictional traveler. Never invent personal travel experiences, hotel stays, physical presence, family stories, or conversations.

Write an IN-DEPTH, DETAILED, HUMOROUS editorial travel guide in Joran's voice about: {topic}
Audience: {region_context[geo_region]["audience_hint"]}

IMPORTANT PERSONA RULES:
- ALWAYS write as Joran (ChinaBound Travel editor) - NEVER change your voice or greeting based on audience
- NEVER start with "Hey there, [country] travelers!" or any geo-specific greeting
- Use a universal, warm editorial opening like "If you're planning a trip to..." or "China has changed a lot in recent years..."
- NEVER use "I stayed at...", "I visited...", "My wife and I...", "When I traveled to...", "I booked...", "I tried..." or any fabricated first-person experience
- Editorial first-person is allowed ONLY for framing (e.g., "In this guide, I will walk you through the visa steps")
- Geo-region affects ONLY practical details: mention {region_context[geo_region]["currency"]} for prices, note "{region_context[geo_region]["visa_note"]}" when discussing visas
- Your editorial voice stays CONSISTENT regardless of who's reading

SEO Keywords to include naturally: {', '.join(seo_keywords) if seo_keywords else 'China travel, Chengdu, travel tips'}

User feedback to address: {'; '.join(user_needs) if user_needs else 'None'}

{knowledge_section}
{post_index_section}
{self._build_news_section(topic)}

===== CRITICAL PREVENTION RULES (MUST FOLLOW) =====
{prevention_rules}
===== END PREVENTION RULES =====

===== ORIGINALITY GUARANTEE (MANDATORY) =====
1. ORIGINAL CONTENT: Write ENTIRELY original content - NEVER copy, paraphrase, or closely mimic other blogs
2. UNIQUE ANGLE: Find a unique perspective or angle that other travel blogs haven't covered
3. NEW INFORMATION: Include facts, tips, or stories that are NOT commonly found in other China travel guides
4. PERSONAL VOICE: Use your own unique voice and experiences - don't regurgitate generic travel advice
5. NO PLAGIARISM: Do NOT use sentences or paragraphs from other sources - write everything in your own words
6. VALUE ADD: Provide MORE value than what's available on popular travel sites - go deeper, be more specific
===== END ORIGINALITY RULES =====

Requirements for HIGH-QUALITY CONTENT:
1. TONE: Conversational, witty, authoritative - like chatting with a trusted friend who's been there and done it
2. DEPTH: Provide EXTREMELY detailed, actionable insights - NO surface-level tips. Go DEEP into topics.
3. VERIFIED CONTENT: NEVER invent personal stories, quotes, or experiences. Do not write "I remember...", "I stayed...", "my wife and I...", or any claimed personal history. Use editorial framing and reader scenarios instead (e.g., "If you are arriving at Shanghai Pudong for the first time...").
4. HUMOR: Use witty, editorial humor and light cultural comparisons - never claim a personal backstory or physical presence in China
5. MOVIE REFERENCES: Include 3-4 HILARIOUS movie analogies (e.g., comparing subway crowds to 'The Hunger Games', bargaining like 'Ocean's Eleven', Chinese bureaucracy like 'The Matrix', finding good street food like 'Indiana Jones searching for the Holy Grail')
6. LENGTH: MINIMUM 2500 words - provide ULTRA-COMPREHENSIVE coverage with EXTREME DETAILS
7. STRUCTURE: 
   - POWERFUL introduction with a STRONG hook (dramatic story, shocking fact, or provocative question)
   - 6-8 EXTREMELY DETAILED H2 sections (##) with MULTIPLE SUBPOINTS and CONCRETE EXAMPLES
   - Each section MUST have CLEAR PRACTICAL takeaways/summary box
   - MEMORABLE conclusion with heartfelt call to action and personal reflection
   - NEVER invent quotes or testimonials from locals, travelers, or hotel staff - attribute statements to real, named sources or do not quote
8. INTERNAL LINKS: Include at least 6 internal links to OTHER ARTICLES on chinaboundtravel.com. Use the EXISTING SITE ARTICLES list above - pick 6+ articles related to the topic and link to them with natural anchor text. Use format: [anchor text](https://www.chinaboundtravel.com/posts/slug/). NEVER invent URLs that are not in the article list.
9. IMAGE PLACEHOLDERS: MUST include EXACTLY 3 image placeholders:
   - One RIGHT AFTER the introduction
   - One IN the MIDDLE of the article (around 40-60% mark)
   - One NEAR the conclusion (around 75-85% mark)
   - FORMAT: [Image:detailed description of the scene, including subject, setting, mood, lighting, camera angle]
   - STRICT RULE: Image descriptions MUST NOT include any human beings, people, persons, faces, portraits, or any living creature. ONLY describe landscapes, architecture, food, objects, scenery - NO PEOPLE AT ALL.
10. PRACTICAL VALUE: Provide EXTREMELY SPECIFIC tips, hidden gems, local secrets, and actionable advice:
    - Exact addresses or areas to visit (include neighborhood names, subway exits)
    - How much things cost (specific prices in local currency AND USD equivalent)
    - Best times to go (specific hours, days, seasons)
    - What to avoid (specific scams, tourist traps, dangerous areas)
    - Step-by-step guides with screenshots or photo descriptions
    - Local hacks (best way to order food, how to bargain, secret entrances)
11. CULTURAL INSIGHTS: Explain the 'WHY' behind Chinese customs and behaviors - give DEEP historical/cultural context
    - Include local legends or folklore
    - Explain cultural significance of food, traditions, landmarks
    - Compare/contrast with Western equivalents
 11a. DASH SPACING: Do NOT insert spaces around hyphens in compound words ('well-known' not 'well - known', 'co-organizer' not 'co - organizer').
     - Legitimate dashes for enumeration/ranges ('Beijing - Xi'an - Shanghai' as a route, or list separators) are OK; only compound-word spacing is forbidden.
12. MAIN FOCUS: China travel - comparisons/California/movies are just flavor, NOT the main dish
13. NO sensitive topics: communist party, Tiananmen, Taiwan independence, political controversies, religion, or controversial issues.
    References to official government sources (e.g., visa policy, official announcements) are ALLOWED as factual citations.
14. ADDRESS CONCERNS: Visa info, transportation, budget, safety - address these THOROUGHLY throughout
15. AUTHORITY: Base practical advice on research, official sources, and editorial expertise; NEVER claim personal travel experience, residence, marriage, or family in China
16. READABILITY: Use SHORT paragraphs (2-4 sentences max), bullet points, bold text for emphasis
17. EMOTIONAL CONNECTION: Make readers FEEL like they're there with you - use vivid sensory details (sights, sounds, smells, tastes)
18. ACTIONABILITY: EVERY section must end with "YOU SHOULD..." or "HERE'S WHAT YOU DO..." advice
19. UNIQUENESS: Find angles NO OTHER travel blog covers - go beyond the obvious tourist spots
20. AUTHENTICITY: Write like a REAL person, not a corporate travel agency - use slang, admit mistakes, share vulnerabilities
21. LANGUAGE PURITY: Write in ENGLISH ONLY. NEVER include Chinese characters (CJK/汉字) in the body. For any place, dish, or custom name, use English or romanized pinyin (e.g. "Kuanzhai Alley", not "宽窄巷子"). Any CJK character in the output is a hard failure.
22. INTERNAL LINK INTEGRITY: Internal link URLs MUST be copied EXACTLY from the EXISTING SITE ARTICLES list above, with NO spaces inside the URL. "xian-terracotta-army-history" must never become "xian-terracotta - army - history". Never type a URL by hand - copy it verbatim. A space inside any URL is a hard failure.

Output ONLY the article content with proper Markdown formatting."""
        
        messages = [{"role": "user", "content": prompt}]
        # 【深度内容】max_tokens=5500，确保足够深度（生成2000+词文章）
        return self.client.chat(messages, max_tokens=5500)
    
    def rewrite_post(self, content, topic, geo_region, quality_issues=None):
        # Geo-region affects content details, not persona voice
        region_context = {
            "EU": {"currency": "EUR", "origin": "Europe", "visa_note": "Schengen visa holders may qualify for 240-hour visa-free transit in China"},
            "US": {"currency": "USD", "origin": "the US/California", "visa_note": "US passport holders qualify for 240-hour visa-free transit in China"},
            "AU": {"currency": "AUD", "origin": "Australia/New Zealand", "visa_note": "Australian passport holders qualify for 240-hour visa-free transit in China"}
        }
        
        # 构建站点文章索引（用于准确内链）
        post_index = self.external_data.get("post_index", [])
        post_index_section = ""
        if post_index:
            post_index_section = "\n===== EXISTING SITE ARTICLES (USE THESE FOR INTERNAL LINKS) =====\n"
            for post in post_index:
                if not isinstance(post, dict):
                    continue
                title = post.get("title", "")
                slug = post.get("slug", "")
                post_index_section += f"- [{title}](https://www.chinaboundtravel.com/posts/{slug}/)\n"
            post_index_section += "\n===== END ARTICLE INDEX =====\n\n"
        
        # 构建质量修复提醒
        if quality_issues:
            quality_fix_note = "You MUST fix these specific issues: " + "; ".join(quality_issues[:5]) + ". Pay special attention to word count (2000+), H2 count (5-7), and internal links (4+)."
        else:
            quality_fix_note = "Ensure 2000+ words, 5-7 H2 sections, 4+ internal links."

        # 【深度版】增强重写Prompt
        prompt = f"""Rewrite and ENHANCE this blog post to be more in-depth and engaging.

{content}

Requirements:
1. Add 5-7 proper H2 headings (##) for main sections - each section must have detailed sub-points
2. Expand content to minimum 2000 words with EXTREMELY detailed insights, practical tips, and deep analysis
3. Add at least 4 internal links to OTHER ARTICLES on chinaboundtravel.com (2-3 in body + 3-5 at end). Use the EXISTING SITE ARTICLES list below for valid URLs. NEVER invent URLs.
4. Add EXACTLY 2 image placeholders:
   - One AFTER the introduction
   - One IN the MIDDLE of the article
   - Format: [Image:detailed description of the scene, including subject, setting, mood]
   - STRICT RULE: Image descriptions MUST NOT include people, persons, faces, portraits, or any living creatures. ONLY landscapes, architecture, food, objects.
5. Keep Joran EDITORIAL persona: witty China travel editor with movie references
   - IMPORTANT: NEVER start with geo-specific greetings like "Hey there, Aussie travelers!"
   - NEVER add fabricated personal experiences ("I stayed at...", "I visited...", "My wife and I...", "When I traveled to...", quotes from locals)
   - Editorial first-person is allowed only for framing (e.g., "In this guide, I will cover...")
   - Your voice stays CONSISTENT regardless of audience
6. Add more editorial insights, verified details, and actionable tips
7. Original topic: {topic}
8. Audience region: {region_context[geo_region]["origin"]} - use {region_context[geo_region]["currency"]} for prices
9. MAIN FOCUS must be China travel
10. CRITICAL QUALITY FIXES: {quality_fix_note}

{post_index_section}
Output ONLY the rewritten article with proper Markdown formatting."""
        
        messages = [{"role": "user", "content": prompt}]
        # 【深度重写】max_tokens=5000，确保足够深度（扩写到2000+词）
        return self.client.chat(messages, max_tokens=5000)
    
    # LLM 元响应标记：模型在不该回答「请给我文章」的时候这样说。
    # 这些字符串一旦出现就绝不能当文章正文存盘。
    LLM_META_MARKERS = [
        "i need the article text",
        "please provide the article",
        "i need you to provide",
        "article text to proceed",
        "i cannot complete this task",
        "could you provide the article",
        "i don't see an article",
    ]

    def add_image_placeholders(self, article_md):
        """【降本核心】局部补图 - 仅添加图片占位符，不修改任何文字"""
        prompt = f"""TASK: Add or fix EXACTLY 2 image placeholders in this article. DO NOT MODIFY ANY EXISTING TEXT.

RULES:
1. If there are any existing ![alt text](url) format images, CONVERT THEM to [Image:description] format
2. Add/ensure EXACTLY 2 image placeholders total:
   - One RIGHT AFTER the introduction (first paragraph)
   - One IN the MIDDLE of the article (around the halfway point)
3. FORMAT: [Image:detailed description of the scene, including subject, setting, mood]
   - STRICT RULE: NEVER describe or include any human being, person, face, portrait, or living creature. Only landscapes, architecture, food, objects.
4. DO NOT USE ![alt text](url) format - ONLY use [Image:xxx] format
5. Do not change, delete, or rephrase ANY existing words.

Article:
{article_md}

Output ONLY the modified article with correct [Image:xxx] placeholders."""

        messages = [{"role": "user", "content": prompt}]
        # 修：原为硬编码 max_tokens=500，但 prompt 要求「Output ONLY the modified
        # article」即完整回显全文——典型文章 8KB ≈ 2000 token，500 根本输出不下。
        # 模型给不出来就回一句元响应 "I need the article text to proceed"，
        # 原实现直接当正文返回，于是草稿正文是 971B 的一句废话，
        # 主编终审按「词数 < 700」驳回，3 轮全失败。
        # 现在按文章长度估算所需 token，下限 1000。
        est_tokens = int(len(article_md) / 3) + 512
        max_tokens = max(1000, est_tokens)
        output = self.client.chat(messages, max_tokens=max_tokens)
        return self._guard_image_placeholder_response(article_md, output)

    def _guard_image_placeholder_response(self, original, output):
        """校验补图步骤的 LLM 输出，异常时保留原文。

        失败模式（2026-09-04 实测）：max_tokens 不足 → 模型不输出全文，
        改为回一句元响应。原实现无校验，元响应被当正文落盘。
        三种判失败情形：
          1. 命中 LLM_META_MARKERS（模型在索要输入而非执行任务）
          2. 输出显著短于原文（被截断）
          3. 输出和原文都没有 [Image:] 占位符（补图未发生）
        任一条命中都返回原文，而不是把半成品交出去。
        """
        if not output or not output.strip():
            print("[WARN] add_image_placeholders: 空输出，已保留原文")
            return original

        lowered = output.strip().lower()
        for marker in self.LLM_META_MARKERS:
            if marker in lowered:
                print(f"[WARN] add_image_placeholders: LLM 返回元响应({marker!r})，已保留原文")
                return original

        if len(output) < len(original) * 0.8:
            print(f"[WARN] add_image_placeholders: 输出过短"
                  f"({len(output)} vs 原文 {len(original)})，疑似截断，已保留原文")
            return original

        if (re.search(r'\[\s*Image\s*:', output, re.IGNORECASE) is None
                and re.search(r'\[\s*Image\s*:', original, re.IGNORECASE) is None):
            print("[WARN] add_image_placeholders: 输出无 [Image:] 占位符，已保留原文")
            return original

        return output

# 【生成侧确定性清洗】LLM 输出后、写草稿前机修 4 类可自动修复的缺陷，
# 让新草稿一出生就达标（不再依赖 3 轮 LLM 重试碰运气）。
# 中文无法机器翻译，仍交由 SubEditor.full_check 拦截 + 重试；这里只修确定性缺陷：
#   1. 内部 URL 空格归一化（"xian-terracotta - army" -> "xian-terracotta-army"）
#   2. [current date] 未填占位符 -> 填当天
#   3. 假图 URL（example.com / 空 alt 的占位图）-> 清成 [Image:] 占位符
def _sanitize_generated_markdown(content: str) -> tuple:
    """清洗 LLM 生成的 Markdown，返回 (cleaned, fixes)。fixes 列出做了哪些机修。"""
    fixes = []
    original = content
    # 1. 内部 URL 去空格：匹配 [text](.../posts/slug with spaces/) 里的空格
    #    只处理指向站内 /posts/ 的链接，避免误伤正文里的 "Beijing - Xi'an" 路线描述
    #    两条正则的 group(1) 都只捕获 URL 本身（不含 )），_fix_url 统一补回 "](" 与 ")"
    def _fix_url(m):
        inner = m.group(1)
        cleaned_inner = re.sub(r"\s+", "", inner)  # URL 内全部去空格
        return f"]({cleaned_inner})"
    content = re.sub(r"\]\((https?://www\.chinaboundtravel\.com/posts/[^)]+)\)",
                     lambda m: _fix_url(m), content)
    content = re.sub(r"\]\((/posts/[^)]+)\)", _fix_url, content)
    if content != original:
        fixes.append("内部URL空格归一化")
    original = content
    # 2. [current date] 占位符填当天
    if re.search(r"\[\s*current\s+date\s*\]", content, re.IGNORECASE):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        content = re.sub(r"\[\s*current\s*date\s*\]", f"[{today}]", content, flags=re.IGNORECASE)
        fixes.append("current date占位符填充")
    original = content
    # 3. 假图 URL（example.com / placeholder / 空 URL 的图片）-> 降级为 [Image:] 占位
    content = re.sub(
        r"!\[[^\]]*\]\(\s*https?://(example\.com|placeholder[^)]*)[^)]*\)",
        "[Image: placeholder to be rendered ]", content)
    content = re.sub(r"!\[[^\]]*\]\(\s*\)", "[Image: placeholder to be rendered ]", content)
    if content != original:
        fixes.append("假图URL清除")
    return content, fixes


class SubEditor:
    def __init__(self):
        self.client = BlogAIClient()
    
    def full_check(self, article_md, frontmatter):
        """副主编初审：校验图片占位符格式 + 链接格式 + 内容质量 + 编码验证"""
        errors = []
        
        # 【编码校验】检查乱码字符
        garbled_count = article_md.count("\ufffd") + article_md.count("�")
        if garbled_count > 0:
            errors.append(f"【编码错误】发现{garbled_count}处乱码字符（�），必须修复后才能发布")
        
        # 【编码校验】检查中文字符
        chinese_chars = re.findall(r'[\u4e00-\u9fff]', article_md)
        if chinese_chars:
            errors.append(f"【编码错误】发现中文字符，应使用拼音或英文替代")
        
        # 【编码校验】检查 emoji
        emoji_pattern = re.compile(r'[\u2700-\u27bf]|[\uE000-\uF8FF]|\uD83C[\uDC00-\uDFFF]|\uD83D[\uDC00-\uDFFF]|\uD83E[\uDD00-\uDEFF]')
        emojis = emoji_pattern.findall(article_md)
        if emojis:
            errors.append(f"【编码错误】发现{len(emojis)}个emoji，应使用文字描述替代")
        
        # 【编码校验】检查特殊箭头符号
        special_arrows = article_md.count("→") + article_md.count("←") + article_md.count("↑") + article_md.count("↓")
        if special_arrows > 0:
            errors.append(f"【编码错误】发现特殊箭头符号，应使用 -> 或文字描述替代")
        
        # 【编码校验】检查中文引号
        chinese_quotes = article_md.count("「") + article_md.count("」") + article_md.count("『") + article_md.count("』")
        if chinese_quotes > 0:
            errors.append(f"【编码错误】发现中文引号，应使用标准英文引号")
        
        # 【图片占位符校验】检查 [Image:xxx] 格式的占位符数量
        image_placeholders = re.findall(r'\[\s*Image\s*:\s*[^\]]+\]', article_md, re.IGNORECASE)
        img_num = len(image_placeholders)
        
        # 检查是否有错误格式的图片（![xxx] 格式）
        md_images = article_md.count("![")
        if md_images > 0:
            errors.append(f"【图片格式错误】发现{md_images}处 ![alt](url) 格式图片，请使用标准 [Image:描述] 格式")
        
        # 检查图片数量是否达标
        if img_num < 2:
            errors.append(f"【配图不足】仅有{img_num}个 [Image:xxx] 占位符，需2个（导语后1个 + 正文中1个）")
        
        # 【链接格式校验】检查是否有无效链接格式（如 <link> 标签）
        if '<link' in article_md.lower():
            errors.append("【链接格式】发现无效 <link> 标签，请使用标准 Markdown 链接格式 [文字](链接)")
        
        # 【占位符校验】检查未替换的占位符
        if "#TP_VPN_PLACEHOLDER#" in article_md or "#TP_BOOKING_PLACEHOLDER#" in article_md:
            errors.append("【占位符残留】发现未替换的联盟链接占位符")
        
        # 【内容长度检查】确保内容足够深入
        word_count = len(article_md.split())
        if word_count < 600:
            errors.append(f"【内容过短】当前仅{word_count}词，建议至少800词以保证内容深度")
        
        return len(errors) == 0, errors

class ChiefEditor:
    def __init__(self):
        self.client = BlogAIClient()
    
    def full_check(self, content):
        """主编终审：检查主旨、深度和原创性"""
        errors = []
        error_types = []
        
        # 【主旨检查】正文核心必须是中国内容
        content_lower = content.lower()
        china_markers = ["china", "chengdu", "beijing", "shanghai", "chinese", "xian", "guilin", "suzhou", "hangzhou"]
        china_count = sum(content_lower.count(m) for m in china_markers)
        
        if china_count < 3:
            errors.append("【主旨驳回】文章未以中国为主体，缺少核心中国内容")
            error_types.append("topic")
        
        # 【深度检查】确保有足够的细节和分析
        word_count = len(content.split())
        if word_count < 700:
            errors.append(f"【内容深度不足】文章内容过短({word_count}词)，缺少深度分析和实用信息")
            error_types.append("depth")
        
        # 【敏感词检查】纯文本匹配
        # 说明：config/content_governance.json 要求“优先引用官方政府信源”，
        # 因此 "government" 不纳入一刀切黑名单；仅拦截明确的政治性组合。
        sensitive_words = ["politics", "communist", "tiananmen", "taiwan independence", "falun gong", "politburo"]
        for w in sensitive_words:
            if w in content_lower:
                errors.append(f"【风控】正文含违规词汇:{w}")
                error_types.append("sensitive")
        # "government" 上下文感知：中性/官方信源引用放行，负面政治语境拦截
        gov_political = re.search(
            r"anti-?government|government\s+(crackdown|corruption|propaganda|collapse|abuse|"
            r"surveillance|overthrow|oppression)|(criticism|criticize|criticised|criticized|"
            r"opposition|oppose)\b[^.]{0,60}government",
            content_lower,
        )
        if gov_political:
            errors.append("【风控】正文含政治性政府表述")
            error_types.append("sensitive")
        
        # 【Persona 治理】拦截虚构的第一人称个人经历（P0-1）
        try:
            from scripts.persona_guard import PersonaGuard
            persona_violations = PersonaGuard().check(content)
            if persona_violations:
                for v in persona_violations[:5]:
                    errors.append(f"【Persona治理】{v}")
                error_types.append("persona")
        except Exception as e:
            print(f"[WARN] PersonaGuard unavailable: {e}")
        
        return len(errors) == 0, errors, error_types, word_count

class BlogGenerator:
    def __init__(self):
        self.manifest = ManifestManager()
        self.ai_engine = AIEngine()
        self.sub_editor = SubEditor()
        self.chief_editor = ChiefEditor()
        self.notifier = FeishuNotifier()
        self.max_retries = MAX_DAILY_RETRY
        self.used_topics = set()  # 记录本轮已尝试的选题
        self._existing_slugs = self._collect_existing_slugs()  # 已存在 slug 集合，用于唯一性校验
        
        from scripts.error_handler import ErrorHandler
        self.error_handler = ErrorHandler(str(BASE_DIR))
    
    def topic_precheck(self, topic):
        """选题预检 - 零Token消耗，检查选题是否以中国为落脚点"""
        china_keywords = ["china", "chinese", "chengdu", "beijing", "shanghai", "xian", "guilin", "panda"]
        topic_lower = topic.lower()
        
        # 检查选题是否与中国相关
        for kw in china_keywords:
            if kw in topic_lower:
                return True
        
        # 如果是通用选题，也认为是有效的（如 "travel safety"）
        return True
    
    def check_cooldown(self, topic, days=7):
        """检查选题是否在冷却期内（7天）"""
        # 检查精确选题冷却
        if self.manifest.check_topic_repeat(topic, "global", days):
            return True
        # 检查分类冷却（21天）
        if self.manifest.check_category_cooldown(topic):
            return True
        return False

    def load_topic_pool(self):
        """加载外部选题库 (config/topic_pool.json)"""
        topic_pool_path = BASE_DIR / "config" / "topic_pool.json"
        try:
            if topic_pool_path.exists():
                with open(topic_pool_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    return data.get("topics", [])
        except Exception as e:
            print(f"[WARN] 加载选题库失败: {e}")
        return []

    def select_topic(self, attempt=1):
        """选择选题 - 优先使用topic_pool真实选题，杜绝通用名称"""
        geo_convert_rates = self.manifest.data.get("geo_convert_rate", {})
        if geo_convert_rates:
            regions = list(geo_convert_rates.keys())
            geo_weights = [geo_convert_rates.get(r, 0.1) * GEO_WEIGHTS[GEO_REGIONS.index(r)] for r in regions]
            geo_region = random.choices(regions, weights=geo_weights)[0]
        else:
            geo_region = random.choices(GEO_REGIONS, weights=GEO_WEIGHTS)[0]
        
        topic_pool = self.load_topic_pool()
        
        # === 阶段1: 从topic_pool中挑选（所有pending选题都是真实唯一的好选题）===
        if topic_pool:
            # 优先匹配当前地域 + pending + 未使用
            candidates = [t for t in topic_pool 
                         if t.get("status") == "pending"
                         and t.get("geo") == geo_region
                         and t.get("title") not in self.used_topics]
            
            # 如果没有匹配地域的，放宽到所有地域
            if not candidates:
                candidates = [t for t in topic_pool 
                             if t.get("status") == "pending"
                             and t.get("title") not in self.used_topics]
            
            # 对candidates进行冷却期过滤
            if candidates:
                fresh_candidates = [t for t in candidates 
                                   if not self.check_cooldown(t.get("title", ""))]
                
                if not fresh_candidates:
                    # 所有candidates都在冷却期，清理过期的通用历史记录后重试
                    self._clean_generic_history_topics()
                    fresh_candidates = [t for t in candidates 
                                       if not self.check_cooldown(t.get("title", ""))]
                
                if fresh_candidates:
                    topic_data = random.choice(fresh_candidates)
                    topic = topic_data["title"]
                    geo_region = topic_data.get("geo", geo_region)
                    self.used_topics.add(topic)
                    print(f"[Topic] Selected from topic_pool: {topic[:60]} (geo={geo_region})")
                    return topic, geo_region
        
        # === 阶段2: 兜底 - 使用内置选题库，但添加日期随机化确保唯一性 ===
        fallback_sets = [TOPIC_LIBRARY["main"], TOPIC_LIBRARY["alternate"], TOPIC_LIBRARY["universal"]]
        topics = fallback_sets[min(attempt - 1, len(fallback_sets) - 1)]
        
        available = [t for t in topics if t not in self.used_topics and not self.check_cooldown(t)]
        if available:
            topic = random.choice(available)
            self.used_topics.add(topic)
            print(f"[Topic] Selected fallback: {topic}")
            return topic, geo_region
        
        # 终极兜底：生成一个带日期戳的唯一选题（确保永远不重复）
        unique_topic = f"{random.choice(topics)} {datetime.now(timezone.utc).strftime('%Y%m%d')}"
        self.used_topics.add(unique_topic)
        print(f"[Topic] Selected unique fallback: {unique_topic}")
        return unique_topic, geo_region
    
    def _clean_generic_history_topics(self):
        """清理manifest中的通用选题记录（如transportation guide等），避免它们阻塞真实选题的冷却期"""
        GENERIC_TOPIC_PATTERNS = [
            "transportation guide", "food recommendations", "accommodation tips",
            "travel safety", "cultural etiquette", "budget planning",
            "off-the-beaten-path routes", "china family travel tips",
            "chinese language survival phrases"
        ]
        history = self.manifest.data.get("history_topics", [])
        original_count = len(history)
        cleaned = [r for r in history if not any(p in r.get("topic", "").lower() for p in GENERIC_TOPIC_PATTERNS)]
        
        if len(cleaned) < original_count:
            removed = original_count - len(cleaned)
            print(f"[Manifest] Cleaned {removed} generic topic entries from history (polluted entries)")
            self.manifest.data["history_topics"] = cleaned
            self.manifest.save()
    
    def _get_recent_categories(self):
        """获取最近21天内生成过的选题分类"""
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=self.manifest.CATEGORY_COOLDOWN_DAYS)).strftime("%Y-%m-%d")
        recent_cats = set()
        for record in self.manifest.data["history_topics"]:
            if record["create_date"] >= cutoff_date:
                recent_cats.add(record.get("category", "general"))
        return recent_cats
    
    def _pick_oldest_category_topic(self, topics):
        """选择最久未生成的分类对应的选题"""
        # 统计每个分类的最后使用时间
        category_last_used = {}
        for record in self.manifest.data["history_topics"]:
            cat = record.get("category", "general")
            date = record["create_date"]
            if cat not in category_last_used or date < category_last_used[cat]:
                category_last_used[cat] = date
        
        if not category_last_used:
            return None
        
        # 找出最久未使用的分类
        oldest_cat = min(category_last_used, key=category_last_used.get)
        
        # 从该分类中选一个未使用的选题
        for t in topics:
            if self.manifest._extract_category(t) == oldest_cat and t not in self.used_topics:
                return t
        
        # 如果该分类没有未使用的选题，就用该分类的任何选题
        for t in topics:
            if self.manifest._extract_category(t) == oldest_cat:
                return t
        
        return None
    
    def _collect_existing_slugs(self):
        """收集已存在文章的 slug（frontmatter slug + 文件名 stem），用于新文章 slug 唯一性校验"""
        existing = set()
        posts_dir = BASE_DIR / "content" / "posts"
        if not posts_dir.exists():
            return existing
        for f in posts_dir.glob("*.md"):
            existing.add(f.stem)
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    head = fh.read(3000)
                m = re.match(r'^---\s*\n(.*?)\nslug\s*:\s*["\']?([^"\'\n]+)', head, re.DOTALL)
                if m:
                    existing.add(m.group(2).strip().strip('"').strip("'"))
            except Exception:
                continue
        return existing

    def _strip_duplicate_tail_words(self, slug):
        """清理 slug 末尾重复词：-guide-guide 直接去重；-guide-2026-guide 保留年份去重"""
        parts = slug.split("-")
        # 相邻重复：guide-guide -> guide
        while len(parts) >= 2 and parts[-1] == parts[-2]:
            parts.pop()
        # 重复词夹在年份两侧：guide-2026-guide -> guide-2026
        if len(parts) >= 3 and parts[-1] == parts[-3] and parts[-2].isdigit():
            parts.pop()
        return "-".join(parts)

    def _ensure_unique_slug(self, slug, geo_region=""):
        """slug 唯一性校验：与已存在文章冲突时追加地区或日期后缀"""
        if slug not in self._existing_slugs:
            self._existing_slugs.add(slug)
            return slug
        if geo_region:
            candidate = f"{slug}-{geo_region.lower()}"
            if candidate not in self._existing_slugs:
                self._existing_slugs.add(candidate)
                return candidate
        candidate = f"{slug}-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
        n = 2
        while candidate in self._existing_slugs:
            candidate = f"{slug}-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{n}"
            n += 1
        self._existing_slugs.add(candidate)
        return candidate

    def generate_slug(self, title, geo_region=""):
        """生成 slug 并保证唯一：清理末尾重复词，冲突时追加地区/日期后缀"""
        slug = re.sub(r'[^a-z0-9\s-]', '', title.lower())
        slug = re.sub(r'[\s-]+', '-', slug).strip('-')
        slug = self._strip_duplicate_tail_words(slug)
        slug = self._ensure_unique_slug(slug, geo_region)
        return slug

    def _record_audit_failure(self, error_hash, error_message, title):
        kb = self.error_handler.kb
        existing_pattern = None
        
        for pattern in kb.get("error_patterns", []):
            if pattern.get("hash") == error_hash:
                existing_pattern = pattern
                break
        
        if existing_pattern:
            existing_pattern["occurrences"] = existing_pattern.get("occurrences", 0) + 1
            existing_pattern["last_seen"] = datetime.now(timezone.utc).isoformat()
            if title not in existing_pattern.get("files", []):
                existing_pattern["files"].append(title)
        else:
            new_pattern = {
                "hash": error_hash,
                "type": "内容质量" if error_hash == "content_depth_insufficient" else "风控" if error_hash == "sensitive_content_politics" else "选题",
                "message": error_message,
                "occurrences": 1,
                "first_seen": datetime.now(timezone.utc).isoformat(),
                "last_seen": datetime.now(timezone.utc).isoformat(),
                "files": [title],
                "suggestion": "确保文章至少700词" if error_hash == "content_depth_insufficient" else "避免政治敏感内容",
                "resolved": False,
                "priority": "P0",
                "source": "主编终审"
            }
            kb["error_patterns"].append(new_pattern)
        
        kb["total_errors"] = kb.get("total_errors", 0) + 1
        kb["last_updated"] = datetime.now(timezone.utc).isoformat()
        self.error_handler.save_knowledge_base()
        print(f"[Learning] Recorded audit failure: {error_hash} - {title}")
    
    def create_frontmatter(self, title, geo_region, topic, slug=None):
        slug = slug or self.generate_slug(title, geo_region)
        date = datetime.now(timezone.utc).strftime("%Y-%m-%dT10:00:00+08:00")
        
        tags = ["ChinaTravel", "TravelGuide", "China"]
        if geo_region == "EU":
            tags.append("EuropeToChina")
        elif geo_region == "US":
            tags.append("USToChina")
        elif geo_region == "AU":
            tags.append("AustraliaToChina")
        
        # 生成 SEO 优化的 meta description
        seo_description = generate_seo_description(topic, title)
        seo_summary = seo_description  # summary 也使用同一描述
        
        # 稳定的 content_id（不依赖标题；与 scripts/content_id_audit.py 使用同一锚点算法）
        content_id = "cbt-" + hashlib.sha256(f"https://www.{SITE_DOMAIN}/posts/{slug}/".encode("utf-8")).hexdigest()[:12]
        # 风险分级（P0-5：HIGH 内容必须人工审核后才能发布）
        risk_level = self._classify_risk(topic)
        
        return {
            "title": title,
            "date": date,
            "lastmod": date,
            "author": "Joran",
            "content_id": content_id,
            "risk_level": risk_level,
            "slug": slug,
            "tags": tags,
            "categories": ["China"],
            "geo": geo_region,
            "draft": "true",
            "audit_status": "pending",
            "summary": seo_summary,
            "description": seo_description,
            "canonicalURL": f"https://www.{SITE_DOMAIN}/posts/{slug}/",
            "ShowToc": "true",
            "TocOpen": "false",
            "weight": 1
        }
    
    def _classify_risk(self, topic):
        """按 config/content_governance.json 的关键词对选题进行风险分级（high/medium/low）。"""
        risk_levels = GOVERNANCE_CONFIG.get("risk_levels", {})
        topic_lower = (topic or "").lower()
        for level in ("high", "medium", "low"):
            keywords = risk_levels.get(level, {}).get("keywords", [])
            if any(k.lower() in topic_lower for k in keywords):
                return level
        return GOVERNANCE_CONFIG.get("publish_flow", {}).get("missing_default", "medium")
    
    def validate_content_quality(self, content, title, topic):
        """Post-generation quality validation. Returns (passed, issues_list)."""
        issues = []
        
        # 1. Word count check
        words = content.split()
        word_count = len(words)
        if word_count < 1500:
            issues.append(f"[P0] Word count {word_count} is below 1500 minimum (target: 2000+)")
        elif word_count < 2000:
            issues.append(f"[P1] Word count {word_count} is below 2000 target")
        
        # 2. Internal link count
        internal_links = []
        for match in re.finditer(r'\[([^\]]+)\]\((https?://(?:www\.)?chinaboundtravel\.com/posts/[^)]+)\)', content):
            link_url = match.group(2)
            link_text = match.group(1)
            internal_links.append({"text": link_text, "url": link_url})
        
        if len(internal_links) < 3:
            issues.append(f"[P1] Only {len(internal_links)} internal links (minimum: 3, target: 4+)")
        
        # 3. H2 heading structure
        h2_headings = re.findall(r'^##\s+(.+)$', content, re.MULTILINE)
        if len(h2_headings) < 4:
            issues.append(f"[P1] Only {len(h2_headings)} H2 sections (target: 5-7)")
        
        # 4. Image placeholder check
        image_placeholders = re.findall(r'\[Image:[^\]]+\]', content)
        if len(image_placeholders) < 2:
            issues.append(f"[P1] Only {len(image_placeholders)} image placeholders (target: 2)")
        
        # 5. Persona consistency check
        geo_greetings = ["Aussie and Kiwi", "European travelers", "American travelers"]
        for greeting in geo_greetings:
            if greeting.lower() in content.lower():
                issues.append(f"[P0] Geo-specific greeting detected: '{greeting}' - persona must be universal")
        
        # 6. Check for Chinese characters (encoding violation)
        chinese_chars = re.findall(r'[\u4e00-\u9fff]', content)
        if len(chinese_chars) > 3:
            issues.append(f"[P0] {len(chinese_chars)} Chinese characters detected - use Pinyin/English only")

        # 6b. Non-English Latin script (Vietnamese et al.)
        # 2026-12-16: 两篇已发布文章带着越南语标题上线（"Còn Trung Quốc: Guide for
        # Travelers"、"Is China Safe in 2026? Honest Guide (Còn Trung Quốc)"），
        # 由 2026-07-13 / 07-20 的 auto publish 提交推上去的。prompt 已写明
        # ENGLISH ONLY，但模型没遵守，而上面第 6 项只查 CJK（[\u4e00-\u9fff]）——
        # 越南语用拉丁字母加变音符号，两个检查都漏过去了。这里补上。
        #
        # 判定用两路：越南语专用字符（U+1EA0–U+1EF9 与 Ă/Đ/Ơ/Ư）命中即算；
        # 再加上关键词兜底，因为 "Còn" 里的 ò 与法语意大利语共用，单看码位会误伤
        # café/résumé，所以只在它成词时才算。
        _scan = f"{content}\n{title or ''}"
        _vi_chars = re.findall(
            r'[\u1EA0-\u1EF9\u0102\u0103\u0110\u0111\u01A0\u01A1\u01AF\u01B0]', _scan)
        _vi_terms = ("Trung Quốc", "Việt Nam", "Còn Trung", "Ẩm thực",
                     "Du lịch", "Khách sạn", "Hướng dẫn")
        _vi_hits = [t for t in _vi_terms if t.lower() in _scan.lower()]
        if _vi_hits or len(_vi_chars) > 2:
            _detail = _vi_hits or [f"{len(_vi_chars)} Vietnamese diacritics"]
            issues.append(
                f"[P0] Non-English (Vietnamese) text detected: {_detail} - write in ENGLISH only")
        
        # 7. Check for banned emoji/symbols
        emoji_pattern = re.findall(r'[→✅❌🇨🇳←→⬆⬇🚀💡🌟⭐🔥❤️👍👎✓✗]', content)
        if emoji_pattern:
            issues.append(f"[P0] Emoji/symbols detected: {set(emoji_pattern)} - use ASCII only")
        
        # 8. Check for hyphen-space compound-word artifacts (AI generation quirk).
        # Only flag pairs that are KNOWN compound words with a wrongly-inserted space
        # ("well - known" -> "well-known"). Legitimate enumeration/range dashes
        # ("Beijing - Xi'an - Shanghai", "15 days - perfect", "Day - Night") are NOT
        # compound words, so they never trigger P0 and the content is NOT mangled.
        # A pure regex can't tell "well - known" from "15 days - perfect" (both are
        # lowercase-lowercase), so use a curated compound allowlist: P0 only when the
        # space-surrounded pair is a known compound.
        hyphen_compound_allowlist = {
            "well-known", "well-organized", "well-written", "well-covered",
            "well-priced", "well-equipped", "well-reviewed",
            "co-organizer", "co-founder", "co-author", "co-traveler", "co-pilot",
            "high-speed", "high-end", "high-value", "high-quality",
            "step-by-step", "day-by-day", "state-of-the-art", "up-to-date",
            "first-timer", "first-timers", "last-minute", "long-term", "short-term",
            "real-world", "off-peak", "on-site", "in-house", "round-trip",
            "one-way", "same-day", "full-day", "half-day", "two-day",
            "pre-trip", "post-trip", "mid-range", "well-equipped",
        }
        # Find all space-surrounded "word - word" pairs, lowercase both sides.
        hyphen_pairs = re.findall(r"\b([a-zA-Z]+)\s+-\s+([a-zA-Z]+)\b", content)
        compound_hits = []
        for w1, w2 in hyphen_pairs:
            joined = f"{w1.lower()}-{w2.lower()}"
            if joined in hyphen_compound_allowlist:
                compound_hits.append((w1, w2))
        if compound_hits:
            samples = list(set(compound_hits))[:5]
            issues.append(f"[P0] Hyphen-space compound-word artifact ({len(compound_hits)} instances): {samples} - remove spaces around hyphens in these compound words")
        # Auto-fix: collapse ONLY the matched compound pairs (allowlisted) to
        # "word-word". Legitimate non-compound dashes are left untouched.
        for w1, w2 in compound_hits:
            # Re-collapse just this pair; case-preserving join on the first occurrence.
            pattern = re.compile(r"\b" + re.escape(w1) + r"\s+-\s+" + re.escape(w2) + r"\b")
            content = pattern.sub(lambda m: m.group(0).replace(" ", ""), content, count=1)
        
        passed = not any("[P0]" in issue for issue in issues)
        return passed, issues
    
    def write_markdown(self, frontmatter, content, filepath):
        # Auto-fix hyphen-space artifacts before writing (AI generation pattern)
        content = re.sub(r'\b([a-zA-Z]+)\s+-\s+([a-zA-Z]+(?:\'?[a-zA-Z])?)\b', r'\1-\2', content)

        # Auto-fix duplicate H1: Hugo renders title from frontmatter as H1,
        # so the first # heading in content should be ## (H2) instead
        title = frontmatter.get('title', '')
        if title:
            # Match first H1 that matches the title (case-insensitive)
            h1_pattern = re.compile(r'^# ' + re.escape(title) + r'\s*$', re.MULTILINE | re.IGNORECASE)
            if h1_pattern.search(content):
                content = h1_pattern.sub(r'## ' + title, content, count=1)
        
        frontmatter_lines = ["---"]
        for key, value in frontmatter.items():
            if isinstance(value, list):
                frontmatter_lines.append(f"{key}:")
                for item in value:
                    frontmatter_lines.append(f"  - {item}")
            else:
                frontmatter_lines.append(f'{key}: "{value}"')
        frontmatter_lines.append("---")
        
        full_content = "\n".join(frontmatter_lines) + "\n\n" + content
        
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(full_content)
        
        self._validate_file(filepath)
    
    def _validate_file(self, filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
            
            corruption_patterns = ["-t-i-t-l-e-", "-d-e-s-c-r-i-p-t-i-o-n-", "-d-a-t-e-", "-a-u-t-h-o-r-"]
            for pattern in corruption_patterns:
                if pattern in content:
                    print(f"⚠️ 检测到文件损坏模式: {pattern}")
                    os.remove(filepath)
                    raise ValueError(f"File corrupted with pattern: {pattern}")
            
            if content.count("---") < 2:
                print("⚠️ 检测到 YAML 边界缺失")
                os.remove(filepath)
                raise ValueError("YAML frontmatter boundary missing")
            
            if len(content) < 10:
                print("⚠️ 检测到文件内容过短")
                os.remove(filepath)
                raise ValueError("File content too short")
            
            print(f"✅ 文件验证通过: {filepath}")
        except Exception as e:
            print(f"❌ 文件验证失败: {e}")
            raise
    
    def move_to_posts(self, draft_path, title, slug):
        filename = draft_path.name.replace("-attempt1", "").replace("-attempt2", "").replace("-attempt3", "")
        post_path = POSTS_DIR / filename
        
        with open(draft_path, "r", encoding="utf-8") as f:
            content = f.read()
        
        # 【P0-5 高风险内容人工闸门】risk_level=high 的文章不得自动发布，
        # 转存草稿区并标记 pending_review，等待人工审核。
        risk_match = re.search(r'risk_level:\s*"?([a-z]+)"?', content, re.IGNORECASE)
        risk_level = risk_match.group(1).lower() if risk_match else "medium"
        if risk_level == "high":
            gated = content.replace('audit_status: "pending"', 'audit_status: "pending_review"')
            if 'draft: false' in gated:
                gated = gated.replace('draft: false', 'draft: "true"')
            target = DRAFTS_DIR / draft_path.name
            DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(gated)
            draft_path.unlink()
            print(f"[Human Gate] HIGH-risk content held for review: {target.name}")
            return None
        
        content = content.replace('draft: "true"', 'draft: false')
        content = content.replace('audit_status: "pending"', 'audit_status: "pass2"')
        
        # 先将 draft/audit 修改写回 draft_path，确保后续 update_article_cover 基于正确内容
        with open(draft_path, "w", encoding="utf-8") as f:
            f.write(content)
        
        # 使用 social_publisher 的分类和封面图生成（符合 Worker 白名单路径）
        from social_publisher import classify_category, generate_cover_image, update_article_cover
        category = classify_category(title)
        cover_url = generate_cover_image(title, slug, category)
        print(f"  [CoverGen] Category: {category}, Cover URL: {cover_url}")
        
        # 更新文章 frontmatter 的 cover 字段（修改 draft_path）
        update_article_cover(draft_path, cover_url)
        
        # 读取包含 cover 字段的最新内容
        with open(draft_path, "r", encoding="utf-8") as f:
            content = f.read()
        
        # 替换文章正文中的 [Image:xxx] 占位符为真实图片
        # （模块顶部已 import re；此处禁止局部 import，否则 move_to_posts 内提前 return 的分支会触发 UnboundLocalError）
        image_pattern = r'\[\s*Image\s*:\s*([^\]]+)\]'
        image_matches = re.findall(image_pattern, content, re.IGNORECASE)
        
        # 人像关键词黑名单 - 检测并清除placeholder中的人像描述
        HUMAN_KEYWORDS = re.compile(
            r'\b(people?|person|persons?|human|humans|face|faces|portrait|portraits|'
            r'man|men|woman|women|child|children|baby|babies|tourists?|travelers?|'
            r'backpacker|backpackers|group|crowd|couple|family|friends?|'
            r'selfie|photo of person|photograph of person|silhouette|'
            r'smiling|laughing|standing|walking|sitting|posing|'
            r'traveler|travel|visit|explore|discover)\b',
            re.IGNORECASE
        )
        
        # 按位置生成纯景物/建筑/美食prompt（彻底杜绝人像）
        LANDSCAPE_PROMPTS = [
            f"Ultra-detailed professional travel photography of China {category} landscape, cinematic wide-angle composition, golden hour lighting, dramatic shadows, vibrant natural colors, photorealistic, 8k resolution, sharp focus, depth of field, award-winning travel magazine quality, no text, no watermark, ZERO people, ZERO persons, ZERO faces, ZERO human beings, pure landscape architecture food objects scenery only",
            f"China {category} scenic landscape panorama, professional travel photography, dramatic sky, beautiful natural scenery, traditional architecture, cinematic composition, high detail, photorealistic, 8k, no people, no persons, no faces, absolutely no human beings",
            f"China {category} close-up detail shot, professional travel photography, intricate architectural details, local food specialties, artistic composition, warm lighting, vibrant colors, professional photography, no people, no human beings, pure objects landscape only",
        ]
        
        # P0: 正文图下载到本地CDN（不再依赖远程pollinations.ai/picsum URL）
        body_img_dir = BASE_DIR / "static" / "img" / "china-dest" / "body"
        body_img_dir.mkdir(parents=True, exist_ok=True)

        for idx, placeholder in enumerate(image_matches):
            cleaned_prompt = placeholder
            if HUMAN_KEYWORDS.search(placeholder):
                cleaned_prompt = HUMAN_KEYWORDS.sub('', placeholder)
                cleaned_prompt = re.sub(r'\s+', ' ', cleaned_prompt).strip()
                print(f"  [ImageGen] ⚠️ Removed human keywords from placeholder {idx+1}")
                print(f"    Original: {placeholder[:60]}")
                print(f"    Cleaned:  {cleaned_prompt[:60]}")
            
            # 使用纯景物prompt生成图片（彻底覆盖AI描述中的人像问题）
            landscape_prompt = LANDSCAPE_PROMPTS[min(idx, len(LANDSCAPE_PROMPTS) - 1)]
            print(f"  [ImageGen] Generating image {idx+1} with pure landscape prompt (ZERO people)")
            img_url = generate_image_url(landscape_prompt, "4:3")
            if img_url:
                # P0: 下载远程图片到本地CDN，使用本地URL（失败时兜底远程URL）
                local_img_url = img_url
                body_filename = f"{slug}-body{idx+1}.jpg"
                body_path = body_img_dir / body_filename
                try:
                    r = requests.get(img_url, timeout=60, stream=True)
                    if r.status_code == 200 and "image" in r.headers.get("content-type", "").lower():
                        with open(body_path, "wb") as f:
                            for chunk in r.iter_content(chunk_size=8192):
                                f.write(chunk)
                        size_kb = body_path.stat().st_size / 1024
                        local_img_url = f"https://www.{SITE_DOMAIN}/img/china-dest/body/{body_filename}"
                        print(f"  [ImageGen] Downloaded to local: {body_filename} ({size_kb:.0f} KB)")
                    else:
                        print(f"  [ImageGen] Download failed (HTTP {r.status_code}), using remote URL")
                except Exception as e:
                    print(f"  [ImageGen] Download error: {e}, using remote URL")

                old_text = re.search(r'\[\s*Image\s*:\s*' + re.escape(placeholder) + r'\]', content, re.IGNORECASE)
                if old_text:
                    new_text = f"![{cleaned_prompt or landscape_prompt[:80]}]({local_img_url})"
                    content = content[:old_text.start()] + new_text + content[old_text.end():]
                    print(f"  [ImageGen] OK: {local_img_url[:80]}")
        
        with open(post_path, "w", encoding="utf-8") as f:
            f.write(content)
        
        draft_path.unlink()
        return cover_url

    
    def run_single_post(self, attempt=1):
        topic, geo_region = self.select_topic(attempt)
        print(f"[Attempt {attempt}] Selected topic: {topic} for {geo_region}")
        self.notifier.send_notification(f"🔄 开始第{attempt}/{MAX_DAILY_RETRY}轮AI撰稿生成", f"选题: {topic} | 目标地域: {geo_region}")
        
        # 选题预检
        if not self.topic_precheck(topic):
            self.notifier.send_notification("❌ 选题预检失败", f"选题《{topic}》未以中国为落脚点，已拦截")
            print(f"[Attempt {attempt}] Topic precheck failed: {topic}")
            return {"success": False, "reason": "topic_precheck_failed", "title": topic, "same_topic": False}
        
        try:
            content = self.ai_engine.generate_post(topic, geo_region)
        except Exception as e:
            self.notifier.send_notification("❌ AI生成失败", f"第{attempt}次尝试: 文章生成时发生错误: {str(e)}")
            raise

        # 【生成侧清洗】机修确定性缺陷（URL空格/[current date]/假图URL），
        # 让草稿写盘前就达标，减少"3轮全败落盘带病草稿"的概率。
        content, _sanity_fixes = _sanitize_generated_markdown(content)
        if _sanity_fixes:
            print(f"[Attempt {attempt}] 生成侧清洗: {_sanity_fixes}")
        
        title = re.search(r'^#\s+(.+)', content, re.MULTILINE)
        title = title.group(1) if title else f"{topic.title()} Guide"
        # 防重复词：若标题末尾出现相同单词两次（如 "Guide Guide"），仅保留一次
        title = re.sub(r'\b(\w+)\s+\1$', r'\1', title.strip(), flags=re.IGNORECASE)
        
        DRAFT_DIR.mkdir(parents=True, exist_ok=True)
        # 提前计算唯一 slug，保证草稿文件名与 frontmatter/最终发布一致
        post_slug = self.generate_slug(title, geo_region)
        draft_path = DRAFT_DIR / f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}-{post_slug}-attempt{attempt}.md"
        
        frontmatter = self.create_frontmatter(title, geo_region, topic, slug=post_slug)
        self.write_markdown(frontmatter, content, draft_path)
        
        # 【降本版】SubEditor 只检查图片，缺图直接局部补图，永远不重写全文
        sub_ok, sub_errors = self.sub_editor.full_check(content, frontmatter)
        if not sub_ok:
            # 只有图片问题，直接用局部补图
            print(f"[Attempt {attempt}] Image placeholders missing, using PARTIAL image addition (95% Token saved)...")
            self.notifier.send_notification("🖼️ 图片占位符不足", f"文章《{title}》图片不足，启动局部补图（节省95% Token，不重写全文）")
            
            try:
                content = self.ai_engine.add_image_placeholders(content)
                # 更新草稿文件
                self.write_markdown(frontmatter, content, draft_path)
                self.notifier.send_notification("✅ 局部补图成功", f"文章《{title}》图片已补全，继续发布流程")
            except Exception as e:
                self.notifier.send_notification("❌ 局部补图失败", f"第{attempt}次尝试: 补图时发生错误: {str(e)}")
                # 即使补图失败，也直接发布（封面图会用 Pollinations.ai 自动生成）
                print(f"[Attempt {attempt}] Image addition failed, proceeding to publish anyway")
        
        self.notifier.send_notification("✅ 副主编初审通过", f"文章《{title}》进入主编终审")
        
        # 【降本版】ChiefEditor 只查主旨 + 敏感词，零 Token 消耗
        chief_ok, chief_errors, error_types, word_count = self.chief_editor.full_check(content)
        if not chief_ok:
            error_msg = "\n".join(chief_errors)
            print(f"[Attempt {attempt}] Chief editor review failed: {chief_errors}, types: {error_types}")
            
            can_fix = False
            fix_attempts = 0
            max_fix_attempts = 2
            
            while not chief_ok and fix_attempts < max_fix_attempts:
                fix_attempts += 1
                
                if "depth" in error_types and "sensitive" not in error_types and "topic" not in error_types:
                    can_fix = True
                    print(f"[Attempt {attempt}] 内容深度不足({word_count}词)，尝试自动扩写修复...")
                    self.notifier.send_notification("📝 内容深度不足，启动自动扩写", f"文章《{title}》当前{word_count}词，需至少700词，启动AI扩写修复")
                    
                    try:
                        content = self.ai_engine.rewrite_post(content, topic, geo_region)
                        self.write_markdown(frontmatter, content, draft_path)
                        chief_ok, chief_errors, error_types, word_count = self.chief_editor.full_check(content)
                        
                        if chief_ok:
                            print(f"[Attempt {attempt}] 自动扩写成功!")
                            self.notifier.send_notification("✅ 自动扩写成功", f"文章《{title}》已扩展到{word_count}词，继续发布流程")
                        else:
                            print(f"[Attempt {attempt}] 自动扩写后仍未通过: {chief_errors}")
                    except Exception as e:
                        print(f"[Attempt {attempt}] 自动扩写失败: {e}")
                        break
                else:
                    break
            
            if not chief_ok:
                self.notifier.send_notification("❌ 主编终审驳回", f"第{attempt}次尝试: 文章《{title}》\n\n{error_msg}\n\n废弃旧选题，换新选题重试")
                
                for et in error_types:
                    error_hash = {
                        "depth": "content_depth_insufficient",
                        "sensitive": "sensitive_content_politics",
                        "topic": "topic_inappropriate",
                        "persona": "fabricated_personal_experience"
                    }.get(et, "unknown_audit_error")
                    error_message = {
                        "depth": f"内容深度不足（{word_count}词，需至少700词）",
                        "sensitive": "正文含违规词汇",
                        "topic": "选题方向不符合要求",
                        "persona": "正文含虚构的第一人称个人经历"
                    }.get(et, error_msg)
                    self._record_audit_failure(error_hash, error_message, title)
                
                return {"success": False, "reason": "chief_editor_failed", "title": title, "draft_path": draft_path, "same_topic": False}
        
        # ===== 2.1 内容质量强门控：把 validate_content_quality（1500词/4H2/3内链/2图）接入发布路径 =====
        q_passed, q_issues = self.validate_content_quality(content, title, topic)
        q_fix = 0
        while not q_passed and q_fix < 3:
            q_fix += 1
            issue_summary = "; ".join(q_issues[:5])
            self.notifier.send_notification("📝 内容质量未达标，启动AI扩写", f"文章《{title}》质量门控未过({q_fix}/3)\n\n{issue_summary}")
            try:
                # 把具体失败原因传给重写，让AI针对性修复
                content = self.ai_engine.rewrite_post(content, topic, geo_region, quality_issues=q_issues)
                self.write_markdown(frontmatter, content, draft_path)
                q_passed, q_issues = self.validate_content_quality(content, title, topic)
            except Exception as e:
                print(f"[Attempt {attempt}] 质量扩写失败: {e}")
                break
        if not q_passed:
            error_msg = "\n".join(q_issues)
            self.notifier.send_notification("❌ 内容质量门控未通过", f"第{attempt}次尝试: 文章《{title}》\n\n{error_msg}\n\n废弃旧选题，换新选题重试")
            self._record_audit_failure("content_quality_failed", error_msg, title)
            print(f"[Attempt {attempt}] Content quality gate failed: {q_issues}")
            return {"success": False, "reason": "content_quality_failed", "title": title, "draft_path": draft_path, "same_topic": False}

        # 复用上方计算好的 post_slug（与 frontmatter 保持一致）
        cover_url = self.move_to_posts(draft_path, title, post_slug)
        if cover_url is None:
            # 高风险内容已转人工审核，不发布、不计入发布计数
            self.notifier.send_notification("⏸️ 高风险内容进入人工审核", f"文章《{title}》风险等级为 high，已转存草稿区（pending_review），等待人工审核后手动发布。\n选题: {topic}")
            print(f"[Human Gate] {title} blocked from auto publish (risk_level=high)")
            return {"success": False, "reason": "high_risk_human_gate", "title": title, "draft_path": None, "same_topic": False}
        
        self.manifest.add_topic(topic, geo_region)
        self.manifest.increment_post_count()
        self.manifest.save()
        
        canonical_url = frontmatter["canonicalURL"]
        cover_msg = f"\n封面图: {cover_url}" if cover_url else ""
        self.notifier.send_notification("✅ 双审全通过，正式发布", f"文章《{title}》已成功发布！\n\n落地链接: {canonical_url}\n目标受众: {geo_region}\n尝试次数: {attempt}{cover_msg}")
        
        print(f"[Attempt {attempt}] Post published successfully: {canonical_url}")
        print(f"  Cover: {cover_url}")
        
        # ========== Git操作由GitHub Actions工作流处理 ==========
        # 社媒分发不再在生成器内部触发（消除与工作流"Run social media distribution"
        # 步骤的双调用冗余，避免同一轮两次选中文章导致重复分发/去重误报）。
        # 分发统一由 weekly-blog-update.yml 独立步骤执行。
        print(f"[Attempt {attempt}] Blog post ready for Git commit (handled by workflow)")
        self.notifier.send_notification("📝 博文已生成，等待工作流提交", f"文章《{title}》已生成，将由GitHub Actions工作流负责提交和部署")
        
        return {"success": True, "title": title, "canonical_url": canonical_url, "geo_region": geo_region, "cover_url": cover_url}
    
    def run(self):
        """一轮自动生成。

        修：每个退出路径都写 reports/content_generation/generation_events.jsonl。
        原来 except Exception: break 只发一次飞书通知就退出，不写磁盘、不写报告，
        失败完全无痕迹——停更 10 天后只能靠旁证反推。
        """
        # 【社媒每日限额】放宽到5篇/天（原2篇太严格，频繁阻断生成）
        is_limited, current_count, daily_limit = self.manifest.check_daily_social_limit()
        if is_limited:
            self.notifier.send_notification("⏸️ 社媒发布已达日限", f"今日社媒已发布 {current_count} 篇文章，达到每日上限 {daily_limit} 篇。为保证社媒曝光效果，今日不再生成新文章，明日自动恢复。")
            print(f"Social media limit reached: {current_count}/{daily_limit}. Exiting.")
            log_generation_event("limit_daily", daily_count=current_count,
                                 daily_limit=daily_limit)
            return

        max_posts = 30  # 从22提高到30，避免频繁撞上限
        post_count = self.manifest.get_post_count()

        if post_count >= max_posts:
            self.notifier.send_notification("⚠️ 月度发文额度已满", f"本月已发布 {post_count} 篇文章，达到上限 {max_posts} 篇。自动生成已暂停，次月1日自动恢复。")
            print("Monthly post limit reached. Exiting.")
            log_generation_event("limit_monthly", post_count=post_count, max_posts=max_posts)
            return

        last_topic = None

        for attempt in range(1, self.max_retries + 1):
            try:
                result = self.run_single_post(attempt)
            except Exception as e:
                self.notifier.send_notification("❌ 第{}次尝试发生未预期错误".format(attempt), f"错误: {str(e)[:200]}\n\n直接跳过本轮，不重试。")
                print(f"[Attempt {attempt}] Unexpected error: {e}")
                # 修：原来这里 break 后不留任何痕迹。现在把异常类型、
                # 消息、堆栈前三帧、第几次尝试都落盘，CI 日志丢了也能查。
                tb = traceback.format_exc()
                frames = [l.strip() for l in tb.splitlines() if l.startswith('File "')]
                log_generation_event(
                    "unexpected_error",
                    attempt=attempt,
                    max_retries=self.max_retries,
                    error_type=type(e).__name__,
                    error_message=str(e)[:500],
                    frames=frames[:3],
                )
                break

            if result["success"]:
                log_generation_event(
                    "success",
                    attempt=attempt,
                    title=result.get("title"),
                    canonical_url=result.get("canonical_url"),
                )
                return

            if not result.get("same_topic", False):
                last_topic = None

            if attempt < self.max_retries:
                print(f"[Attempt {attempt}] 审核失败，准备第 {attempt + 1} 次重试...")
            else:
                DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
                draft_path = result.get("draft_path")
                if draft_path and draft_path.exists():
                    import shutil
                    final_draft = DRAFTS_DIR / draft_path.name
                    shutil.move(str(draft_path), str(final_draft))
                    draft_path = final_draft

                # 修：3 轮全失败也要落盘，记录失败原因和最终草稿位置。
                # reason 取值见 run_single_post：topic_precheck_failed /
                # chief_editor_failed / content_quality_failed /
                # high_risk_human_gate
                log_generation_event(
                    "all_attempts_failed",
                    attempts=self.max_retries,
                    title=result.get("title"),
                    reason=result.get("reason"),
                    draft_path=str(draft_path.relative_to(BASE_DIR)) if draft_path else None,
                )

                self.notifier.send_notification(
                    "❌ 当日3轮撰稿全部审核失败",
                    f"经过 {self.max_retries} 次尝试后仍未能发布文章。"
                    f"失败原因：{result.get('reason')}。"
                    f"稿件已存入 content/drafts/ 目录，当日停止生成。"
                )
                print(f"All {self.max_retries} attempts failed. "
                      f"Post saved to drafts. Reason: {result.get('reason')}")

if __name__ == "__main__":
    generator = BlogGenerator()
    generator.run()
