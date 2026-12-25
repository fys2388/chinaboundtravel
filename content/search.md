---
title: Search | China Travel Guide
description: "Search ChinaBound Travel for China visa guides, Alipay & WeChat Pay setup, eSIM, trains and city guides."
layout: search
summary: search
placeholder: Search for visa, payment, trains, or pandas...
date: '2026-06-02T10:00:00+08:00'
# 2026-12-25 修复：原值是 `robotsdisallow: true`，但 layouts/partials/head.html
# 只认 `robotsNoIndex` / `robots: noindex`，这个键从来没被任何模板读取 ——
# 是个死参数。结果 /search/ 一直返回 200 且无 robots meta，被 Google 索引：
# GA4 实测 12-24 有 1 个真实会话从 Google 落到 /search/（4 次页浏览）。
# 搜索页是空壳页，被索引只会浪费抓取预算并把流量引到无内容页面。
robotsNoIndex: true
---
