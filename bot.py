#!/usr/bin/env python3
"""
Polymarket AI Trading Bot — Lumen Edition
Strategy: mispricing detection + news-driven edge + momentum arb
"""
import os, sys, json, time, logging, asyncio, requests
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

# ─── Logging ────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", mode="a"),
    ],
)
log = logging.getLogger("polymarket-bot")

# ─── Config ──────────────────────────────────────────────────────────────────
POLYGON_KEY    = os.getenv("POLYGON_WALLET_PRIVATE_KEY", "")
API_KEY        = os.getenv("POLYMARKET_API_KEY", "")
API_SECRET     = os.getenv("POLYMARKET_API_SECRET", "")
API_PASSPHRASE = os.getenv("POLYMARKET_API_PASSPHRASE", "")
OPENAI_KEY     = os.getenv("OPENAI_API_KEY", "")
PERPLEXITY_KEY = os.getenv("PERPLEXITY_API_KEY", "")   # optional news layer

MIN_EDGE       = float(os.getenv("MIN_EDGE", "0.04"))   # 4% minimum edge to trade
MAX_POSITION   = float(os.getenv("MAX_POSITION", "20")) # max $20 per trade (adjustable)
DRY_RUN        = os.getenv("DRY_RUN", "true").lower() == "true"  # safe by default

GAMMA_BASE     = "https://gamma-api.polymarket.com"
CLOB_BASE      = "https://clob.polymarket.com"

# ─── Market Fetcher ──────────────────────────────────────────────────────────
class GammaClient:
    def get_markets(self, limit=50):
        """Get top active markets sorted by volume."""
        try:
            r = requests.get(
                f"{GAMMA_BASE}/markets",
                params={"active": "true", "closed": "false", "_limit": limit, "_sort": "volume", "_order": "DESC"},
                timeout=10
            )
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log.error(f"Gamma fetch error: {e}")
            return []

    def get_events(self, limit=20):
        """Get active events."""
        try:
            r = requests.get(
                f"{GAMMA_BASE}/events",
                params={"active": "true", "closed": "false", "_limit": limit},
                timeout=10
            )
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log.error(f"Events fetch error: {e}")
            return []

# ─── Edge Detector ───────────────────────────────────────────────────────────
class EdgeDetector:
    """
    Finds markets where the current price is wrong relative to true probability.
    
    Strategies:
    1. Volume spike → new information → price hasn't caught up yet
    2. Near-resolution markets with extreme prices (0.03 or 0.97)
    3. Correlated market divergence
    4. AI probability estimate vs market price
    """

    def analyze_market(self, market: dict) -> dict | None:
        """
        Returns trade recommendation or None.
        """
        try:
            question      = market.get("question", "")
            outcome_prices = market.get("outcomePrices")
            tokens         = market.get("clobTokenIds")
            volume         = float(market.get("volumeNum", market.get("volume", 0)) or 0)
            liquidity      = float(market.get("liquidity", 0) or 0)

            if not outcome_prices or not tokens:
                return None
            if liquidity < 100:   # skip illiquid
                return None

            prices = []
            try:
                if isinstance(outcome_prices, str):
                    prices = json.loads(outcome_prices)
                else:
                    prices = list(outcome_prices)
                prices = [float(p) for p in prices]
            except Exception:
                return None

            if len(prices) < 2:
                return None

            yes_price = prices[0]
            no_price  = prices[1] if len(prices) > 1 else (1 - yes_price)

            # Strategy A: Extreme near-binary mispricing
            # If YES is very cheap (< 5 cents) but market seems live → check
            if 0.02 < yes_price < 0.06:
                score = self._ai_estimate(question, "YES")
                if score > yes_price + MIN_EDGE:
                    return {
                        "market": market,
                        "side": "YES",
                        "token_id": json.loads(tokens)[0] if isinstance(tokens, str) else tokens[0],
                        "current_price": yes_price,
                        "estimated_prob": score,
                        "edge": round(score - yes_price, 4),
                        "strategy": "extreme_underpriced_yes",
                        "volume": volume,
                        "liquidity": liquidity,
                    }

            # Strategy B: NO very cheap
            if 0.02 < no_price < 0.06:
                score = self._ai_estimate(question, "NO")
                if score > no_price + MIN_EDGE:
                    return {
                        "market": market,
                        "side": "NO",
                        "token_id": json.loads(tokens)[1] if isinstance(tokens, str) else tokens[1],
                        "current_price": no_price,
                        "estimated_prob": score,
                        "edge": round(score - no_price, 4),
                        "strategy": "extreme_underpriced_no",
                        "volume": volume,
                        "liquidity": liquidity,
                    }

            # Strategy C: AI vs market for normal markets (0.2 - 0.8 range)
            if 0.2 <= yes_price <= 0.8:
                score = self._ai_estimate(question, "YES")
                edge = score - yes_price
                if edge > MIN_EDGE:
                    return {
                        "market": market,
                        "side": "YES",
                        "token_id": json.loads(tokens)[0] if isinstance(tokens, str) else tokens[0],
                        "current_price": yes_price,
                        "estimated_prob": score,
                        "edge": round(edge, 4),
                        "strategy": "ai_vs_market",
                        "volume": volume,
                        "liquidity": liquidity,
                    }
                elif edge < -MIN_EDGE:
                    return {
                        "market": market,
                        "side": "NO",
                        "token_id": json.loads(tokens)[1] if isinstance(tokens, str) else tokens[1],
                        "current_price": no_price,
                        "estimated_prob": 1 - score,
                        "edge": round(-edge, 4),
                        "strategy": "ai_vs_market",
                        "volume": volume,
                        "liquidity": liquidity,
                    }

        except Exception as e:
            log.debug(f"Edge analysis error: {e}")

        return None

    def _ai_estimate(self, question: str, outcome: str) -> float:
        """
        Ask LLM to estimate probability. Returns float 0-1.
        Falls back to 0.5 if LLM unavailable.
        """
        if not OPENAI_KEY:
            return 0.5

        try:
            import openai
            client = openai.OpenAI(api_key=OPENAI_KEY)

            prompt = f"""You are a superforecaster. Estimate the probability (0.0 to 1.0) that the following resolves {outcome}.

Question: {question}

Reply ONLY with a decimal number between 0 and 1. Nothing else. Examples: 0.73  or  0.12"""

            resp = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=10,
                temperature=0,
            )
            raw = resp.choices[0].message.content.strip()
            prob = float(raw)
            return max(0.01, min(0.99, prob))

        except Exception as e:
            log.warning(f"AI estimate failed: {e}")
            return 0.5

# ─── Executor ────────────────────────────────────────────────────────────────
class TradeExecutor:
    """
    Executes trades via py-clob-client.
    In DRY_RUN mode: only logs, no real orders.
    """

    def __init__(self):
        self.client = None
        if not DRY_RUN and POLYGON_KEY:
            self._init_client()

    def _init_client(self):
        try:
            from py_clob_client.client import ClobClient
            from py_clob_client.constants import POLYGON

            self.client = ClobClient(
                host=CLOB_BASE,
                key=POLYGON_KEY,
                chain_id=POLYGON,
                signature_type=0,
            )
            if API_KEY:
                self.client.set_api_creds(self.client.create_or_derive_api_creds())
            log.info("CLOB client initialized")
        except Exception as e:
            log.error(f"CLOB init failed: {e}")

    def execute(self, opportunity: dict) -> bool:
        question = opportunity["market"].get("question", "")[:80]
        side      = opportunity["side"]
        price     = opportunity["current_price"]
        edge      = opportunity["edge"]
        strategy  = opportunity["strategy"]
        token_id  = opportunity["token_id"]

        # Size: Kelly-lite — bet edge * MAX_POSITION
        size = round(min(edge * MAX_POSITION * 2, MAX_POSITION), 2)
        size = max(size, 1.0)

        log.info(f"🎯 OPPORTUNITY: {question}")
        log.info(f"   Side={side} Price={price} Edge={edge:.1%} Strategy={strategy}")
        log.info(f"   Size=${size} | Token={token_id}")

        if DRY_RUN:
            log.info(f"   [DRY RUN] Would BUY {size} USDC of {side} @ {price}")
            return True

        if not self.client:
            log.error("No CLOB client, skipping trade")
            return False

        try:
            from py_clob_client.order_builder.constants import BUY
            from py_clob_client.clob_types import OrderArgs, PartialCreateOrderOptions

            order_args = OrderArgs(
                price=price,
                size=size,
                side=BUY,
                token_id=token_id,
            )
            resp = self.client.create_and_post_order(order_args)
            log.info(f"   ✅ ORDER PLACED: {resp}")
            return True
        except Exception as e:
            log.error(f"   ❌ Order failed: {e}")
            return False

# ─── Main Loop ───────────────────────────────────────────────────────────────
class PolymarketBot:
    def __init__(self):
        self.gamma    = GammaClient()
        self.detector = EdgeDetector()
        self.executor = TradeExecutor()
        self.seen     = set()  # track already-processed market IDs

    def scan(self):
        log.info("🔍 Scanning markets...")
        markets = self.gamma.get_markets(limit=100)
        log.info(f"   Got {len(markets)} markets")

        opportunities = []
        for m in markets:
            mid = m.get("id") or m.get("conditionId", "")
            if mid in self.seen:
                continue
            opp = self.detector.analyze_market(m)
            if opp and opp["edge"] >= MIN_EDGE:
                opportunities.append(opp)

        # Sort by edge descending
        opportunities.sort(key=lambda x: x["edge"], reverse=True)

        if not opportunities:
            log.info("   No edges found this scan")
            return

        log.info(f"   Found {len(opportunities)} opportunities")

        # Execute top opportunity per scan
        best = opportunities[0]
        mid = best["market"].get("id", "")
        self.executor.execute(best)
        if not DRY_RUN:
            self.seen.add(mid)  # don't retrade same market in same session

    def run(self, interval_seconds=60):
        log.info(f"🤖 Polymarket Bot starting | DRY_RUN={DRY_RUN} | MIN_EDGE={MIN_EDGE:.0%}")
        log.info(f"   MAX_POSITION=${MAX_POSITION}")

        while True:
            try:
                self.scan()
            except KeyboardInterrupt:
                log.info("Stopped by user")
                break
            except Exception as e:
                log.error(f"Scan error: {e}")
            log.info(f"   Sleeping {interval_seconds}s...")
            time.sleep(interval_seconds)


if __name__ == "__main__":
    bot = PolymarketBot()
    bot.run(interval_seconds=90)   # scan every 90 seconds
