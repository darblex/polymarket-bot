#!/usr/bin/env python3
"""
POLYMARKET AUTO-TRADER — Full Pipeline
Paper mode: tracks virtual P&L, proves strategy works
Live mode: executes real trades (needs POLYGON_WALLET_PRIVATE_KEY)

Run: python3 auto_trader.py
"""
import os, json, time, requests, hashlib, sys
from datetime import datetime, timezone
from xml.etree import ElementTree as ET
from difflib import SequenceMatcher
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), ".env"))

# ─── Config ──────────────────────────────────────────────────────────────────
WALLET_KEY   = os.getenv("POLYGON_WALLET_PRIVATE_KEY", "")
DRY_RUN      = not bool(WALLET_KEY)
MAX_POS_USD  = float(os.getenv("MAX_POSITION", "20"))
MIN_SCORE    = float(os.getenv("MIN_SCORE", "0.45"))
SCAN_INTERVAL= int(os.getenv("SCAN_INTERVAL", "120"))  # seconds

PAPER_FILE   = os.path.expanduser("~/tools/polymarket-bot/paper_trades.json")
LOG_FILE     = os.path.expanduser("~/tools/polymarket-bot/auto_trader.log")
SEEN_FILE    = "/tmp/poly_seen.json"

GAMMA_BASE   = "https://gamma-api.polymarket.com"
CLOB_BASE    = "https://clob.polymarket.com"

RSS_FEEDS = [
    "https://feeds.reuters.com/reuters/topNews",
    "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml",
    "https://feeds.bbci.co.uk/news/rss.xml",
    "https://www.theguardian.com/world/rss",
    "https://rss.cnn.com/rss/edition.rss",
]

# Keywords that strongly affect prediction markets
BULLISH_WORDS = [
    "wins","won","victory","elected","confirmed","acquitted","passes","approved",
    "ceasefire","peace","deal","signed","released","appointed","promoted",
]
BEARISH_WORDS = [
    "loses","lost","defeated","convicted","sentenced","resigned","fired","arrested",
    "died","killed","collapsed","failed","rejected","banned","impeached",
    "invaded","attacked","crisis","emergency",
]

# ─── Logging ─────────────────────────────────────────────────────────────────
def log(msg):
    ts  = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")

# ─── Paper trading ────────────────────────────────────────────────────────────
def load_paper():
    try:
        with open(PAPER_FILE) as f:
            return json.load(f)
    except:
        return {"balance": 200.0, "trades": [], "total_profit": 0.0}

def save_paper(data):
    with open(PAPER_FILE, "w") as f:
        json.dump(data, f, indent=2)

def paper_trade(question, side, price, size, reason):
    data = load_paper()
    if data["balance"] < size:
        log(f"   [PAPER] Insufficient balance ${data['balance']:.2f}")
        return

    trade = {
        "id":        hashlib.md5(f"{question}{side}{price}{time.time()}".encode()).hexdigest()[:8],
        "question":  question,
        "side":      side,
        "price":     price,
        "size":      size,
        "reason":    reason,
        "opened_at": datetime.now(timezone.utc).isoformat(),
        "status":    "open",
        "pnl":       None,
    }
    data["trades"].append(trade)
    data["balance"] -= size
    save_paper(data)

    log(f"   💰 [PAPER TRADE] BUY {side} @ {price:.3f} | ${size:.2f} | {question[:60]}")
    log(f"   Balance: ${data['balance']:.2f}")

def print_paper_pnl():
    data = load_paper()
    trades  = data["trades"]
    open_t  = [t for t in trades if t["status"] == "open"]
    closed  = [t for t in trades if t["status"] == "closed"]
    profit  = sum(t["pnl"] or 0 for t in closed)
    log(f"\n📊 PAPER P&L: Open={len(open_t)} | Closed={len(closed)} | Profit=${profit:.2f} | Balance=${data['balance']:.2f}")

# ─── Market fetcher ───────────────────────────────────────────────────────────
def fetch_markets():
    try:
        r = requests.get(f"{GAMMA_BASE}/events", params={
            "active": "true", "closed": "false",
            "_limit": 100, "_sort": "volume", "_order": "DESC"
        }, timeout=15)
        markets = []
        for e in r.json():
            for m in e.get("markets", []):
                try:
                    op  = m.get("outcomePrices", "[]")
                    liq = float(m.get("liquidity", 0) or 0)
                    if liq < 50:
                        continue
                    prices = json.loads(op) if isinstance(op, str) else list(op)
                    prices = [float(p) for p in prices]
                    tids   = m.get("clobTokenIds", "[]")
                    tids   = json.loads(tids) if isinstance(tids, str) else list(tids)
                    markets.append({
                        "question":  m.get("question", ""),
                        "yes_price": prices[0],
                        "no_price":  prices[1] if len(prices) > 1 else 1 - prices[0],
                        "yes_token": tids[0] if tids else "",
                        "no_token":  tids[1] if len(tids) > 1 else "",
                        "liquidity": liq,
                    })
                except:
                    pass
        return markets
    except Exception as e:
        log(f"Market fetch error: {e}")
        return []

# ─── News fetcher ─────────────────────────────────────────────────────────────
def load_seen():
    try:
        with open(SEEN_FILE) as f:
            return set(json.load(f))
    except:
        return set()

def save_seen(seen):
    with open(SEEN_FILE, "w") as f:
        json.dump(list(seen)[-1000:], f)

def fetch_news(seen):
    new_articles = []
    for url in RSS_FEEDS:
        try:
            r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            root = ET.fromstring(r.content)
            for item in root.iter("item"):
                title = item.findtext("title") or ""
                desc  = item.findtext("description") or ""
                link  = item.findtext("link") or ""
                uid   = hashlib.md5(link.encode()).hexdigest()
                if uid not in seen:
                    new_articles.append({
                        "uid": uid, "title": title,
                        "desc": desc[:200], "link": link,
                        "source": url.split("/")[2],
                    })
        except:
            pass
    return new_articles

# ─── Signal engine ────────────────────────────────────────────────────────────
def score_signal(article, market):
    title = article["title"].lower()
    q     = market["question"].lower()

    # Text similarity
    sim = SequenceMatcher(None, title, q).ratio()

    # Word overlap
    t_words = set(w for w in title.split() if len(w) > 3)
    q_words = set(w for w in q.split() if len(w) > 3)
    overlap = len(t_words & q_words) / max(len(q_words), 1)

    score = max(sim * 1.5, overlap * 2.0)

    # Direction
    direction = None
    for w in BULLISH_WORDS:
        if w in title:
            direction = "YES"
            score *= 1.3
            break
    for w in BEARISH_WORDS:
        if w in title:
            direction = "NO"
            score *= 1.3
            break

    # Edge: how far is price from 0.5?
    yes_p = market["yes_price"]
    no_p  = market["no_price"]

    if direction == "YES":
        edge = max(0, 0.5 - yes_p)   # cheap YES = more edge
    elif direction == "NO":
        edge = max(0, 0.5 - no_p)
    else:
        edge = 0

    return min(score, 0.99), direction, edge

def find_signals(articles, markets):
    signals = []
    for article in articles:
        for market in markets:
            score, direction, edge = score_signal(article, market)
            if score >= MIN_SCORE and direction:
                price = market["yes_price"] if direction == "YES" else market["no_price"]
                signals.append({
                    "score":     round(score, 3),
                    "direction": direction,
                    "edge":      round(edge, 3),
                    "question":  market["question"],
                    "price":     price,
                    "yes_token": market["yes_token"],
                    "no_token":  market["no_token"],
                    "liquidity": market["liquidity"],
                    "news":      article["title"][:100],
                    "source":    article["source"],
                })
    signals.sort(key=lambda x: x["score"], reverse=True)
    # deduplicate by question
    seen_q = set()
    deduped = []
    for s in signals:
        if s["question"] not in seen_q:
            seen_q.add(s["question"])
            deduped.append(s)
    return deduped

# ─── Executor ────────────────────────────────────────────────────────────────
def execute_trade(signal):
    direction = signal["direction"]
    price     = signal["price"]
    question  = signal["question"]
    token_id  = signal["yes_token"] if direction == "YES" else signal["no_token"]

    # Kelly-lite sizing: edge * max_position * 2, capped
    size = min(signal["edge"] * MAX_POS_USD * 3, MAX_POS_USD)
    size = max(round(size, 2), 1.0)

    if DRY_RUN:
        paper_trade(question, direction, price, size, signal["news"])
        return True

    try:
        from py_clob_client.client import ClobClient
        from py_clob_client.constants import POLYGON
        from py_clob_client.order_builder.constants import BUY
        from py_clob_client.clob_types import OrderArgs

        client = ClobClient(host=CLOB_BASE, key=WALLET_KEY, chain_id=POLYGON, signature_type=0)
        order  = OrderArgs(price=price, size=size, side=BUY, token_id=token_id)
        resp   = client.create_and_post_order(order)
        log(f"   ✅ LIVE TRADE: {resp}")
        return True
    except Exception as e:
        log(f"   ❌ Trade failed: {e}")
        return False

# ─── Main loop ────────────────────────────────────────────────────────────────
def run_once():
    seen    = load_seen()
    markets = fetch_markets()
    articles= fetch_news(seen)

    for a in articles:
        seen.add(a["uid"])
    save_seen(seen)

    if not articles:
        return []

    signals = find_signals(articles, markets)
    if not signals:
        return []

    log(f"\n{'='*60}")
    log(f"🔥 {len(signals)} SIGNALS FOUND")
    log(f"{'='*60}")

    executed = 0
    for s in signals[:3]:  # max 3 trades per scan
        log(f"\n🎯 Score={s['score']:.0%} | {s['direction']} @ {s['price']:.3f}")
        log(f"   Market: {s['question'][:70]}")
        log(f"   News:   {s['news'][:70]}")
        log(f"   Edge:   {s['edge']:.1%} | Liq: ${s['liquidity']:.0f}")
        execute_trade(s)
        executed += 1

    print_paper_pnl()
    return signals


def main():
    log(f"\n{'='*60}")
    log(f"🤖 POLYMARKET AUTO-TRADER v2")
    log(f"   Mode: {'🟢 LIVE' if not DRY_RUN else '📝 PAPER'}")
    log(f"   Scan interval: {SCAN_INTERVAL}s")
    log(f"   Min score: {MIN_SCORE:.0%}")
    log(f"   Max position: ${MAX_POS_USD}")
    log(f"{'='*60}\n")

    cycle = 0
    while True:
        cycle += 1
        log(f"⟳ Scan #{cycle} — {datetime.now().strftime('%H:%M:%S')}")
        try:
            run_once()
        except KeyboardInterrupt:
            log("Stopped.")
            break
        except Exception as e:
            log(f"ERROR: {e}")
        log(f"   Sleeping {SCAN_INTERVAL}s...\n")
        time.sleep(SCAN_INTERVAL)


if __name__ == "__main__":
    main()
