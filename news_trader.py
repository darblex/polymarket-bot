#!/usr/bin/env python3
"""
news_trader.py — News latency bot
Listens to RSS feeds, matches to Polymarket markets, flags buy opportunities.
Writes signals to /tmp/poly_signals.json
"""
import requests, json, time, hashlib, os
from datetime import datetime, timezone
from xml.etree import ElementTree as ET
from difflib import SequenceMatcher

SEEN_FILE   = "/tmp/poly_seen_news.json"
SIGNAL_FILE = "/tmp/poly_signals.json"
GAMMA_BASE  = "https://gamma-api.polymarket.com"

RSS_FEEDS = [
    "https://feeds.reuters.com/reuters/topNews",
    "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml",
    "https://feeds.bbci.co.uk/news/rss.xml",
    "https://www.theguardian.com/world/rss",
    "https://feeds.skynews.com/feeds/rss/home.xml",
]

KEYWORDS = [
    "sentenced","conviction","acquitted","verdict","arrested","charged",
    "nba","nhl","playoffs","finals","championship","wins","loses",
    "trump","president","resign","impeach","election",
    "bitcoin","crypto","fed","rate","inflation",
    "war","ceasefire","invasion","attack","missile",
    "china","taiwan","russia","ukraine","nato",
    "ipo","merger","acquisition","bankrupt",
    "pope","cardinal","elected",
]

def load_seen():
    try:
        with open(SEEN_FILE) as f:
            return set(json.load(f))
    except:
        return set()

def save_seen(seen):
    with open(SEEN_FILE, "w") as f:
        json.dump(list(seen)[-500:], f)  # keep last 500

def fetch_news():
    articles = []
    for feed_url in RSS_FEEDS:
        try:
            r = requests.get(feed_url, timeout=10,
                headers={"User-Agent": "Mozilla/5.0"})
            root = ET.fromstring(r.content)
            for item in root.iter("item"):
                title = item.findtext("title") or ""
                desc  = item.findtext("description") or ""
                link  = item.findtext("link") or ""
                text  = (title + " " + desc).lower()
                if any(k in text for k in KEYWORDS):
                    uid = hashlib.md5(link.encode()).hexdigest()
                    articles.append({
                        "uid": uid,
                        "title": title,
                        "desc": desc[:200],
                        "link": link,
                        "source": feed_url.split("/")[2],
                        "ts": datetime.now(timezone.utc).isoformat(),
                    })
        except Exception as e:
            pass
    return articles

def fetch_markets():
    try:
        r = requests.get(f"{GAMMA_BASE}/events", params={
            "active": "true", "closed": "false",
            "_limit": 100, "_sort": "volume", "_order": "DESC"
        }, timeout=15)
        markets = []
        for e in r.json():
            for m in e.get("markets", []):
                op  = m.get("outcomePrices", "[]")
                liq = float(m.get("liquidity", 0) or 0)
                if liq < 100:
                    continue
                try:
                    prices = json.loads(op) if isinstance(op, str) else list(op)
                    prices = [float(p) for p in prices]
                    tokens = m.get("clobTokenIds", "[]")
                    tids   = json.loads(tokens) if isinstance(tokens, str) else list(tokens)
                    markets.append({
                        "question": m.get("question", ""),
                        "yes_price": prices[0],
                        "no_price":  prices[1] if len(prices) > 1 else 1 - prices[0],
                        "yes_token": tids[0] if tids else "",
                        "no_token":  tids[1] if len(tids) > 1 else "",
                        "liquidity": liq,
                    })
                except:
                    pass
        return markets
    except:
        return []

def match_news_to_market(article, markets):
    title = article["title"].lower()
    signals = []
    for m in markets:
        q = m["question"].lower()
        sim = SequenceMatcher(None, title, q).ratio()

        # keyword overlap score
        title_words = set(title.split())
        q_words     = set(q.split())
        overlap     = len(title_words & q_words) / max(len(q_words), 1)

        score = max(sim, overlap)
        if score < 0.15:
            continue

        # Determine signal direction from news sentiment
        positive_words = ["wins","won","acquitted","ceasefire","elected","approved","passed","confirmed"]
        negative_words = ["loses","lost","convicted","sentenced","resigned","impeached","invaded","attacked"]

        direction = None
        if any(w in title.lower() for w in positive_words):
            direction = "YES"
        elif any(w in title.lower() for w in negative_words):
            direction = "NO"

        signals.append({
            "score":     round(score, 3),
            "direction": direction,
            "question":  m["question"],
            "yes_price": m["yes_price"],
            "no_price":  m["no_price"],
            "yes_token": m["yes_token"],
            "no_token":  m["no_token"],
            "liquidity": m["liquidity"],
            "news_title": article["title"],
            "news_source": article["source"],
            "news_link":   article["link"],
            "detected_at": article["ts"],
        })

    signals.sort(key=lambda x: x["score"], reverse=True)
    return signals[:3]

def run():
    print(f"🤖 NEWS TRADER — {datetime.now().strftime('%H:%M:%S')}")
    seen    = load_seen()
    markets = fetch_markets()
    print(f"   Markets loaded: {len(markets)}")

    articles = fetch_news()
    new_articles = [a for a in articles if a["uid"] not in seen]
    print(f"   News: {len(articles)} total, {len(new_articles)} new")

    all_signals = []
    for article in new_articles:
        seen.add(article["uid"])
        signals = match_news_to_market(article, markets)
        if signals:
            print(f"\n📰 NEWS: {article['title'][:80]}")
            for s in signals:
                print(f"   → Match ({s['score']:.0%}): {s['question'][:60]}")
                if s["direction"]:
                    price = s["yes_price"] if s["direction"] == "YES" else s["no_price"]
                    print(f"   💡 Signal: BUY {s['direction']} @ {price:.3f}")
            all_signals.extend(signals)

    save_seen(seen)

    # Write signals file
    existing = []
    try:
        with open(SIGNAL_FILE) as f:
            existing = json.load(f)
    except:
        pass

    all_signals = (all_signals + existing)[:50]
    with open(SIGNAL_FILE, "w") as f:
        json.dump(all_signals, f, indent=2)

    if not all_signals:
        print("   No signals this run")

    print(f"   Done. {len(all_signals)} total signals queued.")
    return all_signals

if __name__ == "__main__":
    run()
