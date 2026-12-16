#!/usr/bin/env python3
"""捡漏 / bug 价雷达 —— 只用 Python 标准库。

流程：并发抓取各正规优惠站的公开 RSS → 解析价格/热度/原价 → 按规则分区打分
→ 用 SQLite 去重（只报新出现的）→ 输出 Markdown + HTML + JSON（JSON 供 AI 复核用）。

用法：
    python3 deal_hunter.py                     # 默认读 config.json，输出到 out/
    python3 deal_hunter.py --all               # 不去重，显示所有符合条件的（调试用）
    python3 deal_hunter.py --state state/seen.db --out out   # 定时任务用这个
    python3 deal_hunter.py --no-enrich         # 不打开帖子页复核，更快
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import email.utils
import html
import json
import re
import sqlite3
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, asdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
NS = {
    "pepper": "http://www.pepper.com/rss",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "media": "http://search.yahoo.com/mrss/",
}

SECTIONS = [
    ("error", "🐞 Bug价 / 价格错误"),
    ("watch", "⭐ 长期关注（始祖鸟 / TNF）"),
    ("electronics", "💻 高价值电子产品（社区高热度）"),
    ("travel", "✈️ 机票 / 酒店 / 出行"),
    ("food", "🍔 餐饮离谱低价"),
    ("general", "🔥 其他全站爆款"),
]


# ---------------------------------------------------------------- 数据结构
@dataclass
class Deal:
    source: str
    region: str
    title: str
    link: str
    guid: str
    published: dt.datetime | None
    currency: str
    price: float | None = None
    original: float | None = None
    heat: int | None = None          # Pepper 系的 ° 温度，或 Slickdeals 的 Thumb Score
    merchant: str = ""
    category: str = ""
    summary: str = ""
    kind: str = ""                   # pepper / slickdeals / travel
    next_best: float | None = None   # 帖子页：其他商家最低价（比价网）
    ref_price: float | None = None   # 帖子页：站方给的参考价（Vergleichspreis）
    expired: bool = False
    maybe_expired: bool = False
    section: str = ""
    score: float = 0.0
    tags: list[str] = field(default_factory=list)

    @property
    def discount(self) -> float | None:
        if self.price is not None and self.original and self.original > self.price > 0:
            return round((1 - self.price / self.original) * 100)
        return None

    @property
    def age_hours(self) -> float | None:
        if not self.published:
            return None
        return (dt.datetime.now(dt.timezone.utc) - self.published).total_seconds() / 3600


# ---------------------------------------------------------------- 抓取
def fetch(url: str, ua: str, timeout: int) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.5"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_fx(ua: str) -> dict[str, float]:
    """欧洲央行每日汇率，返回 1 单位外币 = ? 人民币。失败时用保守的固定值。"""
    fallback = {"EUR": 7.6, "USD": 7.1, "GBP": 9.0, "CNY": 1.0}
    try:
        root = ET.fromstring(fetch("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", ua, 15))
        rates = {c.get("currency"): float(c.get("rate")) for c in root.iter() if c.get("currency")}
        cny = rates["CNY"]
        out = {"EUR": cny, "CNY": 1.0}
        for cur in ("USD", "GBP"):
            if cur in rates:
                out[cur] = cny / rates[cur]
        return out
    except Exception:
        return fallback


# ---------------------------------------------------------------- 解析
NUM = r"(\d{1,3}(?:[.,\s ]\d{3})+(?:[.,]\d{1,2})?(?!\d)|\d+(?:[.,]\d{1,2})?)"


def parse_num(s: str) -> float | None:
    s = s.replace(" ", "").replace(" ", "").replace(" ", "")
    if re.search(r"[.,]\d{1,2}$", s):          # 末尾是小数部分
        dec = s[-3:] if s[-3] in ".," else s[-2:]
        intpart = re.sub(r"[.,]", "", s[: -len(dec)])
        s = intpart + "." + dec[1:]
    else:
        s = re.sub(r"[.,]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def money_in(text: str) -> float | None:
    m = re.search(r"[€$£]\s?" + NUM, text) or re.search(NUM + r"\s?(?:€|EUR|eur|\$|£|USD)", text)
    return parse_num(m.group(1)) if m else None


ORIGINAL_PATTERNS = [
    r"statt(?: regulär| sonst| bisher)?\s*(?:ca\.\s*)?[€$£]?\s?" + NUM,
    r"(?:UVP|PVG|RRP|MSRP|list(?: price)?|reg\.?|regular(?:ly)?|was|vorher|normalerweise|au lieu de|prix (?:de référence|habituel))[:\s]*(?:von\s*)?[€$£]?\s?" + NUM,
    r"(?:Vergleichspreis|Idealo|Geizhals|PVG)[^0-9]{0,25}" + NUM,
]


def find_original(text: str, price: float | None) -> float | None:
    cands = []
    for pat in ORIGINAL_PATTERNS:
        for m in re.finditer(pat, text, re.I):
            v = parse_num(m.group(1))
            if v and (price is None or v > price):
                cands.append(v)
    # 取最小的那个“高于现价”的候选，避免把套装价当原价
    return min(cands) if cands else None


def strip_html(s: str) -> str:
    s = re.sub(r"<br\s*/?>|</p>", " ", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_date(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def parse_feed(raw: bytes, src: dict) -> list[Deal]:
    root = ET.fromstring(raw)
    deals = []
    for it in root.iter("item"):
        title = html.unescape((it.findtext("title") or "").strip())
        link = (it.findtext("link") or "").strip()
        link = re.sub(r"\?utm_[^#]*", "", link)
        desc_html = it.findtext("description") or ""
        content = it.findtext("content:encoded", namespaces=NS) or ""
        summary = strip_html(desc_html)
        d = Deal(
            source=src["name"], region=src["region"], title=title, link=link,
            guid=(it.findtext("guid") or link).strip(),
            published=parse_date(it.findtext("pubDate")),
            currency=src["currency"], category=(it.findtext("category") or "").strip(),
            summary=summary[:400], kind=src["kind"],
        )
        kind = src["kind"]
        if kind == "pepper":
            m = re.match(r"^\s*(-?\d+)°\s*-\s*", title)
            if m:
                d.heat = int(m.group(1))
                d.title = title[m.end():]
            mer = it.find("pepper:merchant", NS)
            if mer is not None:
                d.merchant = mer.get("name", "")
                if mer.get("price"):
                    d.price = parse_num(re.sub(r"[^\d.,]", "", mer.get("price")))
        elif kind == "slickdeals":
            m = re.search(r"Thumb Score:\s*([+-]?\d+)", content)
            if m:
                d.heat = int(m.group(1)) * 3        # 粗略对齐到 Pepper 温度量级
            m = re.search(r"^(.*?)\s+has\s", summary)
            if m and len(m.group(1)) < 40:
                d.merchant = m.group(1)
        if d.price is None:
            d.price = money_in(d.title) or money_in(summary)
        d.original = find_original(d.title + " " + summary, d.price)
        if kind == "travel":
            d.section = "travel"
        deals.append(d)
    return deals


# ---------------------------------------------------------------- 分类与打分
def has_any(text: str, words) -> list[str]:
    return [w for w in words if w in text]


def classify(d: Deal, cfg: dict, fx: dict) -> bool:
    """给 deal 定分区和分数；返回 False 表示丢弃。"""
    th = cfg["thresholds"]
    text = f" {d.title} {d.summary} ".lower()
    cat = d.category.lower()
    heat = d.heat or 0
    price_eur = (d.price or 0) * fx.get(d.currency, 1) / fx["EUR"]

    if d.heat is not None and d.heat < 0:      # 社区判定为差评的直接丢
        return False
    if any(c in cat for c in cfg.get("excluded_categories", [])) or has_any(text, cfg.get("excluded_keywords", [])):
        return False

    err = has_any(text, cfg["error_price_keywords"])
    if err and heat >= th["error_price_min_heat"]:
        d.section, d.tags = "error", d.tags + ["疑似价格错误"]
    else:
        for w in cfg["watchlist"]:
            if has_any(text, w["keywords"]) and (not w.get("must_also") or has_any(text, w["must_also"])):
                d.section, d.tags = "watch", d.tags + [w["label"]]
                break

    if not d.section:
        if has_any(text, cfg["food_keywords"]) and (heat >= 300 or d.source.startswith("Slick")):
            d.section = "food"
        elif (has_any(text, cfg["electronics_keywords"]) or any(c in cat for c in cfg["electronics_categories"])) \
                and heat >= th["electronics_min_heat"] and price_eur >= th["electronics_min_price_eur"]:
            d.section = "electronics"
        elif price_eur >= th["general_min_price_eur"] and heat >= th["general_min_heat"] and (
                heat >= th["general_heat_without_discount"] or (d.discount or 0) >= th["general_min_discount_pct"]):
            d.section = "general"
        elif any(c in cat for c in ("reisen", "voyage", "travel")) and heat >= 300:
            d.section = "travel"
        else:
            return False

    # 打分：热度为主，折扣、绝对节省、新鲜度加成
    disc = d.discount or 0
    saved_eur = ((d.original or 0) - (d.price or 0)) * fx.get(d.currency, 1) / fx["EUR"] if d.original else 0
    age = d.age_hours or 24
    d.score = (
        heat
        + (disc - th["discount_bonus_from_pct"]) * 15 * (disc >= th["discount_bonus_from_pct"])
        + min(saved_eur, 1000) * 0.5
        + (1000 if d.section == "error" else 0)
        - age * 5
    )
    if disc >= 50:
        d.tags.append(f"-{disc}%")
    return True


# ---------------------------------------------------------------- 帖子页复核
def enrich_pepper(d: Deal, ua: str, timeout: int) -> None:
    """打开 Pepper 系帖子页，读出：是否过期、别家最低价、站方参考价、最新热度。"""
    m = re.search(r"-(\d+)$", d.link.rstrip("/"))
    if not m:
        return
    tid = m.group(1)
    page = fetch(d.link, ua, timeout).decode("utf-8", "replace")
    pos = [x.start() for x in re.finditer(r'"threadId":"%s","issueReported"' % tid, page)]
    if not pos:
        return
    before, after = page[max(0, pos[0] - 4000):pos[0]], page[pos[0]:pos[0] + 4000]

    def last(key, seg):
        r = re.findall(r'"%s":([0-9.]+|true|false|null)' % key, seg)
        return r[-1] if r else None

    nb = last("nextBestPrice", before)
    if nb and nb not in ("null", "0"):
        d.next_best = float(nb)
    t = last("temperature", before)
    if t and t != "null":
        d.heat = int(float(t))
    d.expired = last("isExpired", after) == "true"
    d.maybe_expired = last("isMaybeExpired", after) == "true"
    mm = re.search(r'"metadata":\{"title":"[^"]*","description":"([^"]*)"', after)
    if mm:
        desc = json.loads('"' + mm.group(1) + '"')
        r = re.search(r"(?:Vergleichspreis liegt bei|prix de comparaison est de|comparison price is)\D{0,6}" + NUM, desc, re.I)
        if r:
            d.ref_price = parse_num(r.group(1))


def enrich_all(deals: list[Deal], ua: str, timeout: int) -> None:
    targets = [d for d in deals if d.kind == "pepper"]
    with cf.ThreadPoolExecutor(max_workers=4) as ex:   # 对站点客气一点
        list(ex.map(lambda d: _safe(enrich_pepper, d, ua, timeout), targets))
    for d in targets:
        # 别家最低价比帖子里自称的“原价”更可信，有就用它算降幅
        if d.next_best and d.price and d.next_best > d.price:
            d.original = d.next_best
        disc = d.discount or 0
        if disc >= 30:
            d.score += disc * 10
        if d.maybe_expired:
            d.tags.append("可能已过期")


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception:
        pass


# ---------------------------------------------------------------- 去重
def open_state(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, first_seen TEXT, title TEXT, data TEXT)")
    if "data" not in [r[1] for r in con.execute("PRAGMA table_info(seen)")]:
        con.execute("ALTER TABLE seen ADD COLUMN data TEXT")
    return con


def norm_key(d: Deal) -> str:
    """跨站同一条优惠（如 Mydealz 和 Preisjäger 同时转发）用归一化标题合并。"""
    t = re.sub(r"[^a-z0-9]+", " ", d.title.lower())
    return " ".join(sorted(set(t.split()))[:12])


# ---------------------------------------------------------------- 输出
def fmt_money(v: float | None, cur: str) -> str:
    if v is None:
        return "?"
    sym = {"EUR": "€", "USD": "$", "GBP": "£", "CNY": "¥"}.get(cur, cur + " ")
    return f"{sym}{v:,.2f}".replace(".00", "")


def deal_line(d: Deal, fx: dict) -> dict:
    cny = round(d.price * fx.get(d.currency, 1)) if d.price else None
    price = fmt_money(d.price, d.currency)
    if cny and d.currency != "CNY":
        price += f"（≈¥{cny:,}）"
    if d.original:
        label = "别家最低" if d.original == d.next_best else "原价"
        price += f"，{label} {fmt_money(d.original, d.currency)}，便宜 {d.discount}%"
    if d.ref_price and d.ref_price != d.original:
        price += f"，站方参考价 {fmt_money(d.ref_price, d.currency)}"
    age = d.age_hours
    return {
        "title": d.title, "price": price, "merchant": d.merchant or "-",
        "heat": f"{d.heat}°" if d.heat is not None else "-",
        "where": f"{d.region} · {d.source}", "age": f"{age:.0f} 小时前" if age is not None else "不明",
        "tags": " ".join(d.tags), "link": d.link,
    }


def render(sections: dict, fx: dict, errors: list, stats: dict, title: str = "捡漏雷达") -> tuple[str, str]:
    """sections: 分区 key -> deal_line() 产出的 dict 列表。"""
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    md = [f"# {title} · {now}", "",
          f"扫描 {stats['sources_ok']}/{stats['sources']} 个来源，{stats['items']} 条 → 新的值得看 {stats['shown']} 条（已剔除过期 {stats['expired']} 条）"
          f"（汇率：1€≈¥{fx['EUR']:.2f}，1$≈¥{fx.get('USD', 0):.2f}，1£≈¥{fx.get('GBP', 0):.2f}）", ""]
    h = [f"<h1>{title} · {now}</h1><p style='color:#666'>{html.escape(md[2])}</p>"]
    for key, label in SECTIONS:
        items = sections.get(key, [])
        md.append(f"## {label}")
        h.append(f"<h2>{label}</h2>")
        if not items:
            md += ["今天没有新的值得推的。", ""]
            h.append("<p style='color:#999'>今天没有新的值得推的。</p>")
            continue
        h.append("<ol>")
        for l in items:
            md.append(f"1. **{l['title']}**  \n   价格：{l['price']} · 商家：{l['merchant']} · 热度：{l['heat']} · {l['where']} · {l['age']} {l['tags']}  \n   {l['link']}")
            h.append(
                f"<li style='margin-bottom:10px'><a href='{html.escape(l['link'])}'><b>{html.escape(l['title'])}</b></a><br>"
                f"<span>{html.escape(l['price'])}</span> · {html.escape(l['merchant'])} · 🔥{l['heat']} · "
                f"<span style='color:#666'>{html.escape(l['where'])} · {l['age']}</span> <b style='color:#c00'>{html.escape(l['tags'])}</b></li>")
        h.append("</ol>")
        md.append("")
    if errors:
        md += ["---", "无法访问的来源：" + "；".join(errors)]
        h.append(f"<hr><p style='color:#999'>无法访问的来源：{html.escape('；'.join(errors))}</p>")
    return "\n".join(md), "<meta charset='utf-8'><body style='font-family:sans-serif;max-width:820px;margin:auto'>" + "".join(h) + "</body>"


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=HERE / "config.json", type=Path)
    ap.add_argument("--state", default=HERE / "state" / "seen.db", type=Path)
    ap.add_argument("--out", default=HERE / "out", type=Path)
    ap.add_argument("--all", action="store_true", help="忽略去重，显示所有符合条件的")
    ap.add_argument("--no-enrich", action="store_true", help="不打开帖子页复核（更快）")
    ap.add_argument("--window-hours", type=int, default=6, help="recent.* 汇总最近多少小时的条目（Actions 用 12）")
    args = ap.parse_args()

    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    ua, timeout = cfg["user_agent"], cfg["timeout_seconds"]
    t0 = time.time()

    errors, deals = [], []
    with cf.ThreadPoolExecutor(max_workers=12) as ex:
        fx_future = ex.submit(fetch_fx, ua)
        futs = {ex.submit(fetch, s["url"], ua, timeout): s for s in cfg["sources"]}
        for f in cf.as_completed(futs):
            s = futs[f]
            try:
                deals += parse_feed(f.result(), s)
            except Exception as e:
                errors.append(f"{s['name']}（{type(e).__name__}: {str(e)[:60]}）")
        fx = fx_future.result()

    max_age = cfg["max_age_hours"]
    kept = [d for d in deals if (d.age_hours is None or d.age_hours <= max_age) and classify(d, cfg, fx)]

    args.state.parent.mkdir(parents=True, exist_ok=True)
    con = open_state(args.state)
    seen_now, fresh = set(), []
    for d in sorted(kept, key=lambda d: -d.score):
        k = norm_key(d)
        if k in seen_now:
            continue
        seen_now.add(k)
        if not args.all and con.execute("SELECT 1 FROM seen WHERE key=?", (k,)).fetchone():
            continue
        fresh.append(d)

    # 只对候选（每区前 2×limit 条）打开帖子页复核，去掉已过期的
    limit = cfg["thresholds"]["per_section_limit"]
    per_sec: dict[str, int] = {}
    cands = []
    for d in fresh:
        per_sec[d.section] = per_sec.get(d.section, 0) + 1
        if per_sec[d.section] <= limit * 2:
            cands.append(d)
    if not args.no_enrich:
        enrich_all(cands, ua, timeout)
    # 复核后和别家最低价比，降幅太小的（普通促销）也丢掉；bug 价和长期关注不受此限
    min_disc = cfg["thresholds"]["min_discount_vs_next_best_pct"]
    too_small = [d for d in cands if d.discount is not None and d.discount < min_disc
                 and d.section not in ("error", "watch")]
    too_small += [d for d in cands if d.section == "travel" and not d.price]   # 没有价格的新闻稿
    for d in cands:
        if d.next_best and d.price and d.next_best <= d.price and d.section not in ("error", "watch"):
            too_small.append(d)                              # 别家更便宜或一样，不算优惠
    expired = [d for d in cands if d.expired] + too_small
    fresh = sorted([d for d in cands if d not in expired], key=lambda d: -d.score)

    sections: dict[str, list[Deal]] = {}
    for d in fresh:
        lst = sections.setdefault(d.section, [])
        if len(lst) < limit:
            lst.append(d)
    shown = [d for lst in sections.values() for d in lst]

    def record(d: Deal) -> dict:
        return {**asdict(d), "published": d.published.isoformat() if d.published else None,
                "discount": d.discount, "line": deal_line(d, fx)}

    now_dt = dt.datetime.now(dt.timezone.utc)
    if not args.all:
        now = now_dt.isoformat()
        con.executemany("INSERT OR IGNORE INTO seen VALUES (?,?,?,?)",
                        [(norm_key(d), now, d.title, json.dumps(record(d), ensure_ascii=False)) for d in shown]
                        + [(norm_key(d), now, d.title, None) for d in expired])
        con.execute("DELETE FROM seen WHERE first_seen < ?", ((now_dt - dt.timedelta(days=30)).isoformat(),))
        con.commit()

    stats = {"sources": len(cfg["sources"]), "sources_ok": len(cfg["sources"]) - len(errors),
             "items": len(deals), "shown": len(shown), "expired": len(expired)}
    md, page = render({k: [deal_line(d, fx) for d in v] for k, v in sections.items()}, fx, errors, stats)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "digest.md").write_text(md, encoding="utf-8")
    (args.out / "digest.html").write_text(page, encoding="utf-8")
    # 给 AI 复核阶段用：只含入选条目
    (args.out / "shortlist.json").write_text(json.dumps(
        {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(), "fx_to_cny": fx, "errors": errors,
         "deals": [{**asdict(d), "published": d.published.isoformat() if d.published else None,
                    "discount": d.discount} for d in shown]},
        ensure_ascii=False, indent=1), encoding="utf-8")

    # 滚动窗口：最近 N 小时内新出现的全部条目。爬虫跑得比定时任务勤，定时任务读这个就不会漏。
    if not args.all:
        since = (now_dt - dt.timedelta(hours=args.window_hours)).isoformat()
        rows = [(fs, json.loads(js)) for fs, js in con.execute(
            "SELECT first_seen, data FROM seen WHERE data IS NOT NULL AND first_seen >= ?", (since,))]
        recs = sorted(rows, key=lambda r: -r[1]["score"])
        rsec: dict[str, list] = {}
        for fs, r in recs:
            r["first_seen"] = fs
            lst = rsec.setdefault(r["section"], [])
            if len(lst) < limit * 2:
                lst.append(r)
        rmd, rpage = render({k: [r["line"] for r in v] for k, v in rsec.items()}, fx, errors,
                            {**stats, "shown": sum(len(v) for v in rsec.values())},
                            title=f"捡漏雷达（最近 {args.window_hours} 小时）")
        (args.out / "recent.md").write_text(rmd, encoding="utf-8")
        (args.out / "recent.html").write_text(rpage, encoding="utf-8")
        (args.out / "recent.json").write_text(json.dumps(
            {"generated_at": now, "window_hours": args.window_hours, "fx_to_cny": fx, "errors": errors,
             "deals": [r for v in rsec.values() for r in v]}, ensure_ascii=False, indent=1), encoding="utf-8")

    print(md)
    print(f"\n[完成] 用时 {time.time() - t0:.1f}s，输出在 {args.out}/", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
