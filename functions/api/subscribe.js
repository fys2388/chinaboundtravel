/**
 * MailerLite Subscribe + Lead Magnet Delivery API
 * POST /api/subscribe  { email, source?, lead_magnet?: "visa-free-checklist" | "itinerary-template" }
 *
 * P0-FIX (2026-09-07):
 *  - Invalid JSON body now returns 400 instead of 500.
 *  - Invalid email returns 400 (was being intercepted by outer catch).
 *  - Error messages no longer expose internal details.
 *
 * 2026-09-08: Added itinerary-template lead magnet routing.
 */

const LEAD_MAGNETS = {
  'visa-free-checklist': {
    url: 'https://www.chinaboundtravel.com/lead-magnet/china-visa-free-entry-checklist.pdf',
    mlField: 'china-visa-free-entry-checklist',
    group: 'Lead Magnet: Visa-Free Checklist',
    subject: 'Your China Visa-Free Entry Checklist',
    buttonText: 'Download the China Visa-Free Entry Checklist',
    intro: "Thanks for subscribing! Here's your free guide:",
  },
  'itinerary-template': {
    url: 'https://www.chinaboundtravel.com/ebook/7-day-china-itinerary.pdf',
    mlField: '7-day-china-itinerary',
    group: 'Lead Magnet: 7-Day Itinerary',
    subject: 'Your Free 7-Day China Itinerary Template',
    buttonText: 'Download the 7-Day China Itinerary Template',
    intro: "Thanks for subscribing! Here's your free 7-day China itinerary template:",
  },
};
const DEFAULT_MAGNET = 'visa-free-checklist';
const FROM_DEFAULT = 'ChinaBound Travel <joran@chinaboundtravel.com>';

function jsonResponse(body, status = 200, corsHeaders = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...corsHeaders, 'Content-Type': 'application/json' },
  });
}

// 清洗 API token：去除 BOM（\ufeff）、空白和不可见字符。
function cleanToken(token) {
  if (!token) return '';
  token = token.replace(/^\ufeff/, '').replace(/^\s+|\s+$/g, '');
  return token.replace(/[^\x20-\x7E]/g, '');
}

function cors(origin) {
  return {
    'Access-Control-Allow-Origin': origin || 'https://www.chinaboundtravel.com',
    'Access-Control-Allow-Methods': 'POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, Origin',
    'Content-Type': 'application/json',
  };
}

// ── 防刷闸门 (2026-12-25) ───────────────────────────────────────────────
// 背景：2026-12-16 起订阅量异常增长（8 天 18→55 人），而日报的真实访客
// 只有 3-13 人/天。12-24 当天 6 个订阅 vs 3 个真实访客 = 200% 转化率，
// 冷流量不可能做到。根因是本接口此前只校验邮箱格式，没有限流、没有验证码、
// 没有服务端 Origin 校验 —— 机器人可直接 POST 无限写库，而订阅数还是 OKR 指标。
const ALLOWED_HOSTS = ['chinaboundtravel.com', 'www.chinaboundtravel.com'];
// 明显伪造/一次性邮箱域：真实用户不会用 example.com 订阅旅行指南
const FAKE_DOMAIN_RE = /@(example\.(com|org|net)|mailinator\.com|yopmail\.com|guerrillamail\.com|10minutemail\.com|sharklasers\.com|trashmail\.[a-z]+|tempmail\.[a-z]+)$/i;
const RATE_WINDOW_MS = 10 * 60 * 1000;   // 10 分钟窗口
const RATE_MAX = 5;                       // 同 IP 最多 5 次

// 限流桶是 isolate 级内存，不跨实例共享：Cloudflare Pages Functions 会在
// 多实例间负载均衡，所以这只是「提高门槛」，不是硬限流。真正的硬限流要在
// Cloudflare 控制台配 Rate Limiting 规则（见 docs/SUBSCRIBE_ABUSE_FIX.md）。
const rateBucket = new Map();

function hostOf(u) {
  try { return new URL(u).hostname.toLowerCase(); } catch (e) { return ''; }
}

function isAllowedHost(host) {
  if (!host) return false;
  if (ALLOWED_HOSTS.includes(host)) return true;
  // Cloudflare Pages 预览域名（PR/branch 预览会从 *.pages.dev 提交）
  return host.endsWith('.pages.dev');
}

// Turnstile 校验。TURNSTILE_SECRET 未配置时直接放行（skipped），
// 这样代码可以先上线，等控制台配好 site key/secret 后自动生效。
async function verifyTurnstile(secret, token, ip) {
  if (!secret) return { ok: true, skipped: true };
  if (!token) return { ok: false, reason: 'missing_token' };
  const form = new URLSearchParams();
  form.append('secret', secret);
  form.append('response', token);
  if (ip) form.append('remoteip', ip);
  try {
    const r = await fetch('https://challenges.cloudflare.com/turnstile/v0/siteverify', {
      method: 'POST',
      body: form,
    });
    const j = await r.json();
    return { ok: !!j.success, reason: (j['error-codes'] || []).join(',') };
  } catch (e) {
    // 校验服务不可达时放行：宁可漏一次机器人，也不要挡住真实订阅。
    return { ok: true, reason: 'verify_unreachable' };
  }
}

function resolveMagnet(leadMagnetParam) {
  const key = (leadMagnetParam || '').toString().trim();
  return LEAD_MAGNETS[key] || LEAD_MAGNETS[DEFAULT_MAGNET];
}

async function addMailerLiteSubscriber(apiToken, email, source, magnet) {
  const headers = {
    Authorization: `Bearer ${apiToken}`,
    'Content-Type': 'application/json',
  };
  const payload = {
    email,
    fields: {
      signup_source: source || 'article_subscribe',
      lead_magnet: magnet.mlField,
    },
  };
  const resp = await fetch('https://connect.mailerlite.com/api/subscribers', {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
  });
  if (!resp.ok) {
    const text = await resp.text();
    return { ok: false, status: resp.status, detail: text.slice(0, 200) };
  }
  return { ok: true, status: resp.status };
}

async function sendLeadMagnetEmail(resendApiKey, email, magnet, from) {
  const payload = {
    from,
    to: [email],
    subject: magnet.subject,
    html: `
      <p>Hi there,</p>
      <p>${magnet.intro}</p>
      <p><a href="${magnet.url}" style="display:inline-block;padding:12px 22px;background:#0f2b46;color:#fff;text-decoration:none;border-radius:6px;">${magnet.buttonText}</a></p>
      <p>If the button doesn't work, copy this link:<br><code>${magnet.url}</code></p>
      <p>We'll also send occasional China travel updates — no spam, unsubscribe anytime.</p>
      <p>— The ChinaBound Travel editorial team</p>
    `,
  };
  const resp = await fetch('https://api.resend.com/emails', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${resendApiKey}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(payload),
  });
  if (!resp.ok) {
    const text = await resp.text();
    const ct = resp.headers.get('content-type') || '';
    return { ok: false, status: resp.status, detail: text.slice(0, 300), contentType: ct };
  }
  return { ok: true, status: resp.status };
}

export async function onRequestPost({ request, env }) {
  const origin = request.headers.get('Origin') || request.headers.get('origin');
  const corsHeaders = cors(origin);

  if (request.method === 'OPTIONS') {
    return new Response(null, { status: 204, headers: corsHeaders });
  }

  // 闸门 1：Origin/Referer 必须是本站。CORS 响应头只是浏览器侧的礼貌约定，
  // 机器人用 curl/fetch 直接 POST 时完全无视它 —— 必须在服务端自己判。
  const reqOrigin = origin || request.headers.get('Referer') || '';
  if (!isAllowedHost(hostOf(reqOrigin))) {
    return jsonResponse({ error: 'Forbidden origin', success: false }, 403, corsHeaders);
  }

  // 闸门 2：只接受 application/json。表单式/纯文本提交多为脚本。
  const ctype = (request.headers.get('Content-Type') || '').toLowerCase();
  if (!ctype.includes('application/json')) {
    return jsonResponse({ error: 'Unsupported content type', success: false }, 415, corsHeaders);
  }

  // P0-FIX v2: 先读 text 再手动 JSON.parse，确保解析错误100%被捕获
  let body;
  try {
    const rawText = await request.text();
    body = JSON.parse(rawText);
  } catch (jsonErr) {
    return jsonResponse({ error: 'Invalid JSON body', success: false }, 400, corsHeaders);
  }

  // 闸门 3：蜜罐。真实用户看不到这个字段（CSS 移出视口），
  // 机器人会自动填满所有 input。命中就返回 200 假成功，让它以为得手，
  // 但绝不写 MailerLite —— 这样不会给攻击者任何反馈信号。
  if (String(body.hp || body.website || '').trim() !== '') {
    return jsonResponse({
      success: true, delivered_pdf: true, subscriber_created: true, detail: 'ok',
    }, 200, corsHeaders);
  }

  // 闸门 4：限流（isolate 级尽力而为，见 rateBucket 注释）
  const clientIp = request.headers.get('CF-Connecting-IP') || '';
  if (clientIp) {
    const now = Date.now();
    const hits = (rateBucket.get(clientIp) || []).filter((t) => now - t < RATE_WINDOW_MS);
    if (hits.length >= RATE_MAX) {
      return jsonResponse({ error: 'Too many requests', success: false }, 429, corsHeaders);
    }
    hits.push(now);
    rateBucket.set(clientIp, hits);
    // 防止 Map 在长生命周期 isolate 里无限增长
    if (rateBucket.size > 5000) rateBucket.clear();
  }

  // 闸门 5：Turnstile（配好 TURNSTILE_SECRET 后自动生效，未配置则跳过）
  const ts = await verifyTurnstile(cleanToken(env.TURNSTILE_SECRET), body.turnstile_token, clientIp);
  if (!ts.ok) {
    return jsonResponse({ error: 'Verification failed', success: false }, 403, corsHeaders);
  }

  try {
    const email = (body.email || '').toString().trim().toLowerCase();
    const source = (body.source || 'article_subscribe').toString();
    const magnet = resolveMagnet(body.lead_magnet);
    const magnetUrl = env.LEAD_MAGNET_URL || magnet.url;
    const from = env.FROM_EMAIL || FROM_DEFAULT;

    const emailRe = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
    if (!email || !emailRe.test(email)) {
      // P0-FIX: 确保无效 email 返回 400，不被外层 catch 拦截
      return jsonResponse({ error: 'Invalid email address', success: false }, 400, corsHeaders);
    }
    // 闸门 6：一次性/伪造邮箱域
    if (FAKE_DOMAIN_RE.test(email)) {
      return jsonResponse({ error: 'Disposable email not allowed', success: false }, 400, corsHeaders);
    }

    const apiToken = cleanToken(env.MAILERLITE_API_TOKEN);
    const resendApiKey = cleanToken(env.RESEND_API_KEY);

    const result = {
      // success 在下方根据「每个已配置步骤是否都成功」计算 —— 绝不预设 true。
      success: false,
      delivered_pdf: false,
      subscriber_created: false,
      lead_magnet: magnet.mlField,
      detail: '',
    };

    // 1) MailerLite subscriber
    if (apiToken) {
      const ml = await addMailerLiteSubscriber(apiToken, email, source, magnet);
      if (ml.ok) result.subscriber_created = true;
      else result.detail = (result.detail + ` MailerLite:${ml.status}`).trim();
    } else {
      result.detail = (result.detail + ' MailerLite:not_configured').trim();
    }

    // 2) Send PDF via Resend
    if (resendApiKey) {
      const em = await sendLeadMagnetEmail(resendApiKey, email, magnet, from);
      if (em.ok) result.delivered_pdf = true;
      else result.detail = (result.detail + ` Resend:${em.status}:ct=${em.contentType || 'none'}:len=${em.detail ? em.detail.length : 0}:body=[${(em.detail || '').slice(0, 200)}]`).trim();
    } else {
      result.detail = (result.detail + ' Resend:not_configured').trim();
    }

    // P0-FIX (2026-09-20): success 必须反映客户是否真的收到了东西。
    // 旧实现无条件 success:true —— 实测真实邮箱订阅返回
    // {"success":true,"delivered_pdf":false,"detail":"Resend:422..."}，
    // 前端只看 success 就显示「your guide is on its way」，而 PDF 根本没发出去。
    // 客户被给了一个假承诺，然后永远不会回来。
    // 新契约：每个「已配置」的步骤都必须成功才算 success；未配置不算失败。
    // pdf_url 始终返回，前端可以拿它做兜底直链。
    result.pdf_url = magnetUrl;
    result.mailerlite_configured = Boolean(apiToken);
    result.resend_configured = Boolean(resendApiKey);
    result.success = (result.subscriber_created || !apiToken)
                   && (result.delivered_pdf || !resendApiKey);

    if (!result.success) {
      return jsonResponse({
        ...result,
        error: 'Your guide could not be delivered right now. Use the download '
             + 'link below, or try again in a few minutes.',
      }, 200, corsHeaders);
    }

    return jsonResponse(result, 200, corsHeaders);
  } catch (err) {
    console.error('Subscribe error:', err.message);
    // P0-FIX: 不向客户端暴露内部错误细节
    return jsonResponse({ error: 'Internal server error', success: false }, 500, corsHeaders);
  }
}

export async function onRequestOptions({ request }) {
  const origin = request.headers.get('Origin') || request.headers.get('origin');
  return new Response(null, { status: 204, headers: cors(origin) });
}
