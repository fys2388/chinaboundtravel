# 订阅接口防刷（/api/subscribe）

> 2026-12-25 建立。对应 `functions/api/subscribe.js` 里的「六道闸门」。

## 为什么需要这个

2026-12-16 起 MailerLite 订阅量异常增长：8 天从 18 人涨到 55 人，而同期日报的
**真实访客只有 3-13 人/天**（按 `engagedSessions` 口径）。12-24 当天更是 6 个订阅
对 3 个真实访客 = **200% 转化率** —— 冷流量不可能做到。

根因：该接口此前只校验邮箱格式，**没有限流、没有验证码、没有服务端 Origin 校验**，
机器人可以直接 `curl -X POST /api/subscribe` 无限写库。而订阅数是 OKR 指标
（`config/okr.json` 的 `email` KR），等于 KR 可以被外部刷满。

同日核查还发现：55 个订阅者状态全部是 `active`（无 `unconfirmed`），说明没有双重
确认，机器人提交后直接进库。

## 代码已实现的六道闸门

| # | 闸门 | 行为 |
|---|---|---|
| 1 | Origin / Referer 校验 | 必须来自 `chinaboundtravel.com` / `www.` / `*.pages.dev`，否则 403 |
| 2 | Content-Type 校验 | 只收 `application/json`，否则 415 |
| 3 | 蜜罐字段 `hp` | 非空即返回假成功（200）但**不写 MailerLite**，不给攻击者反馈信号 |
| 4 | 限流 | 同 IP 10 分钟内最多 5 次，超出 429 |
| 5 | Turnstile | 配了 `TURNSTILE_SECRET` 才校验；未配则跳过 |
| 6 | 伪造域名黑名单 | `example.com` / mailinator / yopmail / tempmail 等直接 400 |

闸门 1/2/3/6 已生效，**不需要额外配置**。

## 还需要在 Cloudflare 控制台做的事

### A. 启用 Turnstile（推荐）

1. Cloudflare 控制台 → **Turnstile** → Add widget
   - Domain: `chinaboundtravel.com`
   - Widget mode: **Managed**
2. 拿到 **Site Key**（公开）和 **Secret Key**（保密）
3. Pages 项目 → Settings → Environment variables 添加：
   - `TURNSTILE_SECRET` = Secret Key（加密保存）
4. 把 Site Key 告诉维护者，需要在前端两个表单里挂 widget 并随请求提交
   `turnstile_token`。服务端已经在校验这个字段，缺前端挂载则 token 为空 →
   只要配了 `TURNSTILE_SECRET`，未带 token 的请求会被 403 拒掉。
   **顺序很重要：先挂前端 widget，再配 `TURNSTILE_SECRET`，否则真实用户会被挡住。**

### B. 配硬限流（推荐）

代码里的限流是 isolate 级内存，不跨实例共享（Cloudflare Pages Functions 会在多实例
间负载均衡），只是「提高门槛」。真正的硬限流要在控制台配：

控制台 → **Security → WAF → Rate limiting rules** → Create rule

- Rule name: `subscribe-abuse`
- If incoming requests match: `URI Path equals /api/subscribe` **AND**
  `Request Method equals POST`
- Rate: **10 requests per 1 minute**
- Action: **Block**
- (可选) Response: 429

### C. 建议开启双重确认（产品决策，非技术问题）

MailerLite 后台 → Subscribers → Settings → 启用 **Double opt-in**。
代价是转化率会下降（用户要点确认邮件），收益是库里只有真实且有意愿的地址。
当前 55 个订阅者全部 `active`、无一 `unconfirmed`，说明现在是单重确认。

## 已污染的存量数据

12-16 至 12-24 新增的 46 个订阅者（`created_at` 落在该区间）**高度疑似机器人**：
- 12-24 当天 6 个订阅 vs 3 个真实访客
- 域名分布：yahoo 34 + aol 8 = 76%（机器人常用的易注册域名）
- 2 个 `example.com`（2026-09-07 / 2026-10-01，旧测试数据）

**尚未清理**：这是对生产数据的破坏性操作，需要人工确认后再做。建议的判定方式见
`reports/` 下对应日报的真实访客数，凡是「当日订阅 > 当日 engagedSessions」的日期，
其订阅都值得怀疑。

## 相关测试

`tests/test_subscribe_abuse_guard.py` —— 六道闸门 + 前端蜜罐 + 死参数检查，
共 14 个用例。删除任何一道闸门都会让对应用例失败。
