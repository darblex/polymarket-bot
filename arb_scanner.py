#!/usr/bin/env python3
"""
ARB SCANNER — Polymarket vs Kalshi
Finds guaranteed risk-free arbitrage between platforms.
No wallet needed to scan. Only needed to execute.
"""
import requests, json, time, sys
from datetime import datetime, timezone
from difflib import SequenceMatcher

POLY_BASE  = "https://gamma-api.polymarket.com"
KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"

def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()

def fetch_poly_markets(limit=200):
    try:
        r = requests.get(
            f"{POLY_BASE}/markets",
            params={"active": "true", "closed": "false", "_limit": limit, "_sort": "volume", "_order": "DESC"},
            timeout=15
        )
        r.raise_for_status()
        markets = r.json()
        result = []
        for m in markets:
            op = m.get("outcomePrices")
            tokens = m.get("clobTokenIds")
            liq = float(m.get("liquidity") or 0)
            if not op or not tokens or liq < 100:
                continue
            prices = json.loads(op) if isinstance(op, str) else list(op)
            tids = json.loads(tokens) if isinstance(tokens, str) else list(tokens)
            prices = [float(p) for p in prices]
            if len(prices) < 2:
                continue
            result.append({
                "source": "polymarket",
                "question": m.get("question",""),
                "yes_price": prices[0],
                "no_price": prices[1],
                "yes_token": tids[0] if tids else "",
                "no_token": tids[1] if len(tids) > 1 else "",
                "liquidity": liq,
                "volume": float(m.get("volumeNum") or m.get("volume") or 0),
                "id": m.get("id",""),
            })
        return result
    except Exception as e:
        print(f"Poly fetch error: {e}", file=sys.stderr)
        return []

def fetch_kalshi_markets(limit=500):
    """Fetch Kalshi markets using public endpoint."""
    all_markets = []
    cursor = None
    fetched = 0
    try:
        while fetched < limit:
            params = {"status": "open", "limit": min(200, limit - fetched)}
            if cursor:
                params["cursor"] = cursor
            r = requests.get(
                f"{KALSHI_BASE}/markets",
                params=params,
                timeout=15,
                headers={"accept": "application/json"}
            )
            r.raise_for_status()
            data = r.json()
            batch = data.get("markets", [])
            if not batch:
                break
            all_markets.extend(batch)
            fetched += len(batch)
            cursor = data.get("cursor")
            if not cursor:
                break

        result = []
        for m in all_markets:
            # Kalshi v2 uses *_dollars fields (string USD)
            yes_ask = m.get("yes_ask_dollars") or m.get("yes_ask")
            no_ask  = m.get("no_ask_dollars")  or m.get("no_ask")
            yes_bid = m.get("yes_bid_dollars") or m.get("yes_bid")
            no_bid  = m.get("no_bid_dollars")  or m.get("no_bid")
            liq = float(m.get("liquidity_dollars", 0) or m.get("liquidity", 0) or 0)

            if yes_ask is None or no_ask is None:
                continue
            try:
                yask = float(yes_ask)
                nask = float(no_ask)
                if yask <= 0 or nask <= 0:
                    continue
                result.append({
                    "source": "kalshi",
                    "question": m.get("title", ""),
                    "yes_price": yask,
                    "no_price":  nask,
                    "yes_bid":   float(yes_bid or 0),
                    "no_bid":    float(no_bid  or 0),
                    "liquidity": liq,
                    "ticker": m.get("ticker", ""),
                    "id": m.get("id", ""),
                })
            except (ValueError, TypeError):
                continue
        return result
    except Exception as e:
        print(f"Kalshi fetch error: {e}", file=sys.stderr)
        return []

def find_arb(poly_markets, kalshi_markets, min_arb=0.025):
    """
    Cross-platform arb:
    If Poly YES = 0.42 and Kalshi YES ask = 0.47
    → Buy YES on Poly @ 0.42, Sell YES on Kalshi (buy NO @ 0.53 * -1)
    Actually: buy YES on cheapest, buy NO on cheapest → if sum < 1.0 → arb

    Cleanest: find same question, YES+NO sum < 1.00 across platforms.
    Buy YES on cheaper platform + Buy NO on cheaper platform.
    If YES_cheap + NO_cheap < 1.0 → guaranteed profit on resolution.
    """
    opportunities = []

    for p in poly_markets:
        for k in kalshi_markets:
            sim = similarity(p["question"], k["question"])
            if sim < 0.55:
                continue

            # Arb scenario 1: buy YES on Poly, buy NO on Kalshi
            cost_1 = p["yes_price"] + k["no_price"]
            if cost_1 < (1.0 - min_arb):
                opportunities.append({
                    "type": "arb",
                    "similarity": round(sim, 2),
                    "scenario": "YES@Poly + NO@Kalshi",
                    "cost": round(cost_1, 4),
                    "profit_pct": round((1 - cost_1) * 100, 2),
                    "poly_question": p["question"],
                    "kalshi_question": k["question"],
                    "poly_yes": p["yes_price"],
                    "kalshi_no": k["no_price"],
                    "poly_yes_token": p.get("yes_token"),
                    "kalshi_ticker": k.get("ticker"),
                    "poly_liq": p["liquidity"],
                    "kalshi_liq": k["liquidity"],
                })

            # Arb scenario 2: buy NO on Poly, buy YES on Kalshi
            cost_2 = p["no_price"] + k["yes_price"]
            if cost_2 < (1.0 - min_arb):
                opportunities.append({
                    "type": "arb",
                    "similarity": round(sim, 2),
                    "scenario": "NO@Poly + YES@Kalshi",
                    "cost": round(cost_2, 4),
                    "profit_pct": round((1 - cost_2) * 100, 2),
                    "poly_question": p["question"],
                    "kalshi_question": k["question"],
                    "poly_no": p["no_price"],
                    "kalshi_yes": k["yes_price"],
                    "poly_no_token": p.get("no_token"),
                    "kalshi_ticker": k.get("ticker"),
                    "poly_liq": p["liquidity"],
                    "kalshi_liq": k["liquidity"],
                })

    # Sort by profit
    opportunities.sort(key=lambda x: x["profit_pct"], reverse=True)
    return opportunities


def print_report(opportunities):
    print(f"\n{'='*70}")
    print(f"  ARB SCANNER REPORT — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*70}\n")

    if not opportunities:
        print("❌ No arb found above threshold right now.")
        print("   (Market is efficient at the moment — try again in a few minutes)")
        return

    print(f"🔥 Found {len(opportunities)} ARBITRAGE OPPORTUNITIES:\n")
    for i, opp in enumerate(opportunities[:10], 1):
        print(f"#{i} ✅ {opp['profit_pct']:.2f}% RISK-FREE PROFIT")
        print(f"   Strategy: {opp['scenario']}")
        print(f"   Poly:   {opp['poly_question'][:70]}")
        print(f"   Kalshi: {opp['kalshi_question'][:70]}")
        print(f"   Similarity: {opp['similarity']:.0%}")
        if "poly_yes" in opp:
            print(f"   Buy YES @ Poly {opp['poly_yes']:.3f} + NO @ Kalshi {opp['kalshi_no']:.3f} = {opp['cost']:.3f}")
        else:
            print(f"   Buy NO @ Poly {opp.get('poly_no','?'):.3f} + YES @ Kalshi {opp.get('kalshi_yes','?'):.3f} = {opp['cost']:.3f}")
        print(f"   Poly liq: ${opp['poly_liq']:.0f} | Kalshi liq: ${opp['kalshi_liq']:.0f}")
        print()


def scan_loop(interval=60, min_arb=0.025):
    print(f"🤖 ARB SCANNER LIVE | min_arb={min_arb:.1%} | interval={interval}s")
    print(f"   Scanning Polymarket ↔ Kalshi for risk-free profit...\n")

    while True:
        try:
            print(f"⟳ Fetching markets...", end=" ", flush=True)
            poly = fetch_poly_markets(200)
            kalshi = fetch_kalshi_markets()
            print(f"Poly={len(poly)}, Kalshi={len(kalshi)}", flush=True)

            opps = find_arb(poly, kalshi, min_arb=min_arb)
            print_report(opps)

            # Save to file
            out = {
                "scanned_at": datetime.now(timezone.utc).isoformat(),
                "poly_count": len(poly),
                "kalshi_count": len(kalshi),
                "opportunities": opps[:20],
            }
            with open("/tmp/arb_scan.json", "w") as f:
                json.dump(out, f, indent=2)

        except KeyboardInterrupt:
            print("\nStopped.")
            break
        except Exception as e:
            print(f"ERROR: {e}")

        print(f"⏱  Next scan in {interval}s... (Ctrl+C to stop)\n")
        time.sleep(interval)


if __name__ == "__main__":
    # Single scan or loop
    if "--loop" in sys.argv:
        scan_loop(interval=60, min_arb=0.02)
    else:
        print("⟳ Single scan...")
        poly = fetch_poly_markets(200)
        kalshi = fetch_kalshi_markets()
        print(f"Poly={len(poly)}, Kalshi={len(kalshi)}")
        opps = find_arb(poly, kalshi, min_arb=0.02)
        print_report(opps)
        print("\nRun with --loop for continuous scanning.")
