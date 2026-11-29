"""60s API 单脚本抓取模板（按需裁剪后执行）。

抓取与格式化必须在同一个 python 调用里完成：每次 python 调用都是新的 stdin，
变量不会跨调用保留。失败端点要用 fetch() 的重试兜住，不要让整次抓取挂掉。
"""

import json
import time

import httpx


def fetch(url, retries=3):
    for i in range(retries):
        try:
            r = httpx.get(url, timeout=20, follow_redirects=True)
            d = json.loads(r.content.decode('utf-8'))
            if d.get('data') is not None:
                return d['data']
        except Exception:
            if i < retries - 1:
                time.sleep(1)
    return None

# Fetch all needed endpoints in one script
data_60s = fetch('https://60s.viki.moe/v2/60s') or {}
weibo = fetch('https://60s.viki.moe/v2/weibo') or []
douyin = fetch('https://60s.viki.moe/v2/douyin') or []
zhihu = fetch('https://60s.viki.moe/v2/zhihu') or []
hn = fetch('https://60s.viki.moe/v2/hacker-news/top') or []
gold = fetch('https://60s.viki.moe/v2/gold-price') or {}
exchange = fetch('https://60s.viki.moe/v2/exchange-rate?currency=CNY') or {}

output = []

# 1. 每日早报 — news 是 list[str]，直接遍历
output.append("# 今日热点速览")
output.append("> 数据来源: 60s API\n")
output.append("## 每日要闻")
for item in (data_60s.get('news') or [])[:12]:
    output.append(f"- {item}")  # item 直接是字符串
tip = data_60s.get('tip') or ''
if tip:
    output.append(f"\n💡 每日一言: {tip}")

# 2. 微博热搜
output.append("\n---\n## 🔥 微博热搜 TOP15")
for i, item in enumerate(weibo[:15], 1):
    if isinstance(item, dict):
        output.append(f"{i}. {item.get('title', '')} — 热度 {item.get('hot_value', '')}")

# 3. 抖音热点
output.append("\n---\n## 🎵 抖音热点 TOP10")
for i, item in enumerate(douyin[:10], 1):
    if isinstance(item, dict):
        output.append(f"{i}. {item.get('title', '')} — 热度 {item.get('hot_value', '')}")

# 4. 知乎热榜
output.append("\n---\n## 📘 知乎热榜 TOP10")
for i, item in enumerate(zhihu[:10], 1):
    if isinstance(item, dict):
        output.append(f"{i}. {item.get('title', '')} — {item.get('hot_value_desc', '')} · {item.get('answer_cnt', '')}条回答")

# 5. Hacker News
output.append("\n---\n## 💻 Hacker News TOP10")
for i, item in enumerate(hn[:10], 1):
    if isinstance(item, dict):
        output.append(f"{i}. {item.get('title', '')} — {item.get('score', '')} points")

# 6. 金价
output.append("\n---\n## 💰 金价与汇率")
for m in (gold.get('metals') or [])[:4]:
    if isinstance(m, dict):
        output.append(f"- {m.get('name', '')}: ¥{m.get('sell_price', '')}/克")
for s in (gold.get('stores') or [])[:6]:
    if isinstance(s, dict):
        output.append(f"- {s.get('brand', '')}: ¥{s.get('price', '')}/克")

# 7. 汇率 — 注意字段名是 updated 不是 updated_at
rates = exchange.get('rates') or []
base = exchange.get('base_code', 'CNY')
updated = exchange.get('updated', '')  # 字符串时间，如 "2026/10/30 08:02:31"
key_cur = ['USD', 'EUR', 'GBP', 'JPY', 'HKD']
output.append(f"\n汇率 (基准: {base})")
for r in rates:
    if isinstance(r, dict) and r.get('currency') in key_cur:
        output.append(f"- 1 {base} = {r.get('rate', '')} {r.get('currency', '')}")
if updated:
    output.append(f"更新时间: {updated}")

text = '\n'.join(output)
print(text[:3000])
