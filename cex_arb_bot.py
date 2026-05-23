#!/usr/bin/env python3
"""
CEX LATENCY ARB BOT — The $313→$438K Strategy
========================================
Strategy: Monitor BTC/ETH price on Binance WebSocket (real-time, sub-second).
          When price moves decisively → bet on Polymarket 1-hour crypto markets
          BEFORE Polymarket's oracle updates (~2-30 second lag).

This is exactly how 0x8dxd turned $313 into $438K in December 2025:
- 98% win rate, 6,615+ trades
- Exploits CEX→Polymarket price lag

Requirements:
  - Polymarket account with USDC on Polygon
  - POLYGON_WALLET_PRIVATE_KEY in .env
  - No paid API needed (Binance WebSocket is free)
"""

import asyncio, json, os, time, requests, sys
from datetime import datetime, timezone
from collections import deque
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), ".env"))

WALLET_KEY  = os.getenv("POLYGON_WALLET_PRIVATE_KEY", "")
DRY_RUN     = not bool(WALLET_KEY)
MAX_POS_USD = float(os.getenv("MAX_POSITION", "15"))
CLOB_BASE   = "https://clob.polymarket.com"
GAMMA_BASE  = "https://gamma-api.polymarket.com"

# ── Strategy config ──────────────────────────────────────────────────────────
MOVE_THRESHOLD  = 0.004   # 0.4% price move = signal (BTC moves ~$40 on $100k)
CONFIDENCE_WIN  = 0.80    # only bet if probability of winning > 80%
MAX_TRADES_HOUR = 20      # rate limit self (Polymarket limits ~10 orders/sec)

# ── BTC/ETH price markets on Polymarket (1-hour windows) ─────────────────────
# These are the markets the latency bots exploit
# Format: question about "will BTC be above $X at T:00?"
CRYPTO_SEARCH_TERMS = [
    "bitcoin above", "btc above", "bitcoin higher", "btc price",
    "ethereum above", "eth above", "eth price",
    "will btc", "will bitcoin", "will eth", "will ethereum",
    "crypto price", "bitcoin end",
]

LOG_FILE = os.path.expanduser("~/tools/polymarket-bot/cex_arb.log")

def log(msg):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


# ── Price tracker ────────────────────────────────────────────────────────────
class PriceTracker:
    def __init__(self, symbol):
        self.symbol  = symbol
        self.history = deque(maxlen=60)  # last 60 ticks
        self.current = None
        self.prev    = None

    def update(self, price: float):
        self.prev    = self.current
        self.current = price
        self.history.append({"price": price, "ts": time.time()})

    def direction(self, window_seconds=5) -> tuple[str | None, float]:
        """
        Returns (direction, confidence) based on recent price action.
        direction: "UP", "DOWN", or None
        confidence: 0.0 - 1.0
        """
        if len(self.history) < 3:
            return None, 0.0

        now   = time.time()
        recent = [h for h in self.history if now - h["ts"] <= window_seconds]
        if len(recent) < 2:
            return None, 0.0

        start_price = recent[0]["price"]
        end_price   = recent[-1]["price"]
        move        = (end_price - start_price) / start_price

        if abs(move) < MOVE_THRESHOLD:
            return None, 0.0

        # Confidence = how consistent is the move?
        direction = "UP" if move > 0 else "DOWN"
        consistent = sum(
            1 for i in range(1, len(recent))
            if (recent[i]["price"] - recent[i-1]["price"]) * (1 if direction == "UP" else -1) > 0
        ) / max(len(recent) - 1, 1)

        confidence = min(abs(move) / (MOVE_THRESHOLD * 3) * consistent, 0.98)
        return direction, confidence


# ── Polymarket market finder ──────────────────────────────────────────────────
def fetch_crypto_markets():
    """Fetch active Polymarket crypto price markets."""
    try:
        # Search via CLOB API
        all_markets = []
        cursors = ["MA=="]
        
        for cursor in cursors[:3]:
            r = requests.get(
                f"{CLOB_BASE}/markets",
                params={"next_cursor": cursor, "limit": 500},
                timeout=15
            )
            data = r.json()
            markets = data.get("data", [])
            
            for m in markets:
                if not m.get("active") or m.get("closed"):
                    continue
                q = m.get("question", "").lower()
                if any(term in q for term in CRYPTO_SEARCH_TERMS):
                    tokens = m.get("tokens", [])
                    for t in tokens:
                        price = float(t.get("price", 0) or 0)
                        if 0.05 < price < 0.95:
                            all_markets.append({
                                "question": m.get("question", ""),
                                "outcome":  t.get("outcome", ""),
                                "price":    price,
                                "token_id": t.get("token_id", ""),
                                "active":   m.get("active"),
                            })

        # Also try Gamma events
        r2 = requests.get(f"{GAMMA_BASE}/events", params={
            "active": "true", "closed": "false", "_limit": 100
        }, timeout=15)
        for e in r2.json():
            for m in e.get("markets", []):
                q = m.get("question", "").lower()
                if not any(term in q for term in CRYPTO_SEARCH_TERMS):
                    continue
                op  = m.get("outcomePrices", "[]")
                liq = float(m.get("liquidity", 0) or 0)
                if liq < 100:
                    continue
                try:
                    prices = json.loads(op) if isinstance(op, str) else list(op)
                    tids   = json.loads(m.get("clobTokenIds", "[]"))
                    prices = [float(p) for p in prices]
                    if prices and 0.05 < prices[0] < 0.95:
                        all_markets.append({
                            "question": m.get("question", ""),
                            "outcome":  "Yes",
                            "price":    prices[0],
                            "token_id": tids[0] if tids else "",
                            "active":   True,
                            "liq":      liq,
                        })
                except:
                    pass

        log(f"Found {len(all_markets)} crypto markets")
        return all_markets

    except Exception as e:
        log(f"Market fetch error: {e}")
        return []


def find_directional_bet(markets, direction: str, asset: str) -> dict | None:
    """
    Given price direction UP/DOWN, find the best market to bet on.
    UP  → look for "will X be ABOVE Y" → bet YES
    DOWN → look for "will X be ABOVE Y" → bet NO (or "BELOW" → YES)
    """
    asset_lower = asset.lower()
    candidates  = []

    for m in markets:
        q = m["question"].lower()
        if asset_lower not in q and asset_lower[:3] not in q:
            continue

        price    = m["price"]
        token_id = m["token_id"]
        outcome  = m.get("outcome", "Yes")

        # "above" = YES outcome
        if "above" in q or "higher" in q or "over" in q:
            if direction == "UP":
                # price moving up → YES more likely → buy YES if cheap
                if 0.1 < price < 0.7:  # not already priced in
                    edge = 0.5 - abs(price - 0.6)  # favor prices near 0.5-0.7
                    candidates.append({**m, "side": "YES", "edge": edge})
            else:
                # price moving down → YES less likely → buy NO
                no_price = 1 - price
                if 0.1 < no_price < 0.7:
                    edge = 0.5 - abs(no_price - 0.6)
                    candidates.append({**m, "side": "NO", "edge": edge,
                                       "token_id": token_id, "price": no_price})

    if not candidates:
        return None

    candidates.sort(key=lambda x: x["edge"], reverse=True)
    return candidates[0]


# ── Trade executor ────────────────────────────────────────────────────────────
def execute_trade(token_id: str, side: str, price: float, size: float, question: str):
    log(f"  {'[PAPER]' if DRY_RUN else '[LIVE]'} BUY {side} @ {price:.3f} | ${size:.2f}")
    log(f"  Market: {question[:70]}")

    if DRY_RUN:
        # Update paper trades
        paper_file = os.path.expanduser("~/tools/polymarket-bot/paper_trades.json")
        try:
            with open(paper_file) as f:
                data = json.load(f)
        except:
            data = {"balance": 200.0, "trades": [], "total_profit": 0.0}

        if data["balance"] < size:
            log(f"  [PAPER] Low balance: ${data['balance']:.2f}")
            return False

        data["trades"].append({
            "question": question, "side": side, "price": price, "size": size,
            "opened_at": datetime.now(timezone.utc).isoformat(),
            "status": "open", "pnl": None, "strategy": "cex_latency_arb"
        })
        data["balance"] -= size
        with open(paper_file, "w") as f:
            json.dump(data, f, indent=2)
        log(f"  Paper balance: ${data['balance']:.2f}")
        return True

    try:
        from py_clob_client.client import ClobClient
        from py_clob_client.constants import POLYGON
        from py_clob_client.order_builder.constants import BUY
        from py_clob_client.clob_types import OrderArgs

        client = ClobClient(host=CLOB_BASE, key=WALLET_KEY, chain_id=POLYGON, signature_type=0)
        order  = OrderArgs(price=price, size=size, side=BUY, token_id=token_id)
        resp   = client.create_and_post_order(order)
        log(f"  ✅ ORDER: {resp}")
        return True
    except Exception as e:
        log(f"  ❌ Order failed: {e}")
        return False


# ── WebSocket price listener ──────────────────────────────────────────────────
async def binance_price_stream(trackers: dict, markets: list, trade_counter: list):
    """
    Connect to Binance WebSocket, stream BTC/ETH prices,
    detect moves, and fire trades on Polymarket.
    """
    import websockets

    symbols = list(trackers.keys())
    streams = "/".join(f"{s.lower()}usdt@aggTrade" for s in symbols)
    ws_url  = f"wss://stream.binance.com:9443/stream?streams={streams}"

    log(f"🔌 Connecting to Binance WebSocket: {streams}")

    last_trade_time = {}
    min_gap_seconds = 30  # minimum gap between trades per market

    async with websockets.connect(ws_url, ping_interval=20) as ws:
        log("✅ Connected! Watching for price moves...")
        async for raw in ws:
            try:
                msg    = json.loads(raw)
                data   = msg.get("data", {})
                stream = msg.get("stream", "")

                # Parse price
                price_str = data.get("p")
                if not price_str:
                    continue
                price  = float(price_str)
                symbol = data.get("s", "").replace("USDT", "")

                tracker = trackers.get(symbol)
                if not tracker:
                    continue

                tracker.update(price)
                direction, confidence = tracker.direction(window_seconds=8)

                if direction and confidence >= CONFIDENCE_WIN:
                    now = time.time()
                    last = last_trade_time.get(symbol, 0)

                    if now - last < min_gap_seconds:
                        continue  # too soon

                    if trade_counter[0] >= MAX_TRADES_HOUR:
                        log(f"  Rate limit: {MAX_TRADES_HOUR} trades/hour reached")
                        await asyncio.sleep(60)
                        trade_counter[0] = max(0, trade_counter[0] - 5)
                        continue

                    log(f"\n🚨 SIGNAL: {symbol} {direction} | confidence={confidence:.0%} | price=${price:,.2f}")

                    # Find matching Polymarket market
                    bet = find_directional_bet(markets, direction, symbol)
                    if not bet:
                        log(f"  No matching market found for {symbol} {direction}")
                        continue

                    # Size: scale with confidence
                    size = min(confidence * MAX_POS_USD * 1.5, MAX_POS_USD)
                    size = max(round(size, 2), 1.0)

                    success = execute_trade(
                        token_id=bet["token_id"],
                        side=bet["side"],
                        price=bet["price"],
                        size=size,
                        question=bet["question"],
                    )

                    if success:
                        last_trade_time[symbol] = now
                        trade_counter[0] += 1
                        log(f"  Trades this hour: {trade_counter[0]}/{MAX_TRADES_HOUR}")

            except Exception as e:
                log(f"WebSocket parse error: {e}")


# ── Main ──────────────────────────────────────────────────────────────────────
async def main():
    log("=" * 60)
    log("🤖 CEX LATENCY ARB BOT — Based on 0x8dxd Strategy")
    log(f"   Mode: {'📝 PAPER (no wallet)' if DRY_RUN else '🟢 LIVE TRADING'}")
    log(f"   Threshold: {MOVE_THRESHOLD:.1%} move | Min confidence: {CONFIDENCE_WIN:.0%}")
    log(f"   Max position: ${MAX_POS_USD} | Max trades/hr: {MAX_TRADES_HOUR}")
    log("=" * 60)

    # Load crypto markets
    log("Loading Polymarket crypto markets...")
    markets = fetch_crypto_markets()

    if not markets:
        log("⚠️  No crypto markets found. Running in demo mode.")
        log("   The 1-hour BTC/ETH price markets are the key targets.")
        log("   Check polymarket.com/markets?category=crypto")

    trackers = {
        "BTC": PriceTracker("BTC"),
        "ETH": PriceTracker("ETH"),
        "SOL": PriceTracker("SOL"),
    }
    trade_counter = [0]

    # Reset trade counter every hour
    async def reset_counter():
        while True:
            await asyncio.sleep(3600)
            trade_counter[0] = 0
            log("Trade counter reset (new hour)")

    await asyncio.gather(
        binance_price_stream(trackers, markets, trade_counter),
        reset_counter(),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("Stopped.")
