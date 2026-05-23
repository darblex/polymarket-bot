#!/usr/bin/env python3
"""
polymarket_scan.py — Pure data fetcher.
Writes market opportunities to /tmp/poly_scan.json for Lumen agent to analyze.
"""
import json, requests, sys, time
from datetime import datetime, timezone

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE  = "https://clob.polymarket.com"

def fetch_markets(limit=80):
    try:
        r = requests.get(
            f"{GAMMA_BASE}/markets",
            params={"active": "true", "closed": "false", "_limit": limit, "_sort": "volume", "_order": "DESC"},
            timeout=15
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return []

def fetch_orderbook(token_id: str):
    try:
        r = requests.get(f"{CLOB_BASE}/book", params={"token_id": token_id}, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None

def summarize_markets(markets):
    results = []
    for m in markets:
        try:
            question = m.get("question", "")
            op = m.get("outcomePrices")
            tokens = m.get("clobTokenIds")
            volume = float(m.get("volumeNum") or m.get("volume") or 0)
            liquidity = float(m.get("liquidity") or 0)
            end_date = m.get("endDate", "")

            if not op or not tokens or liquidity < 50:
                continue

            prices = json.loads(op) if isinstance(op, str) else list(op)
            tids = json.loads(tokens) if isinstance(tokens, str) else list(tokens)
            prices = [float(p) for p in prices]

            if len(prices) < 2 or len(tids) < 2:
                continue

            yes_p = prices[0]
            no_p  = prices[1]

            results.append({
                "id": m.get("id", ""),
                "question": question,
                "yes_price": yes_p,
                "no_price": no_p,
                "yes_token": tids[0],
                "no_token": tids[1],
                "volume_24h": volume,
                "liquidity": liquidity,
                "end_date": end_date,
            })
        except Exception:
            continue

    return results

if __name__ == "__main__":
    print("Fetching Polymarket markets...", file=sys.stderr)
    markets = fetch_markets(80)
    summary = summarize_markets(markets)
    print(f"Got {len(summary)} tradeable markets", file=sys.stderr)

    out = {
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "count": len(summary),
        "markets": summary
    }
    with open("/tmp/poly_scan.json", "w") as f:
        json.dump(out, f, indent=2)

    print(json.dumps(out, indent=2))
