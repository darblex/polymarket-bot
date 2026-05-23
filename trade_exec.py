#!/usr/bin/env python3
"""
trade_exec.py — Execute a single Polymarket trade.
Usage: python3 trade_exec.py <token_id> <side> <price> <size_usdc>
side: YES or NO
Requires POLYGON_WALLET_PRIVATE_KEY in environment or .env
"""
import sys, os, json
from dotenv import load_dotenv

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), ".env"))

POLYGON_KEY = os.getenv("POLYGON_WALLET_PRIVATE_KEY", "")
CLOB_BASE   = "https://clob.polymarket.com"
DRY_RUN     = os.getenv("DRY_RUN", "true").lower() == "true"

def execute_trade(token_id: str, side: str, price: float, size: float):
    print(f"{'[DRY RUN] ' if DRY_RUN else ''}Trade: {side} {size} USDC @ {price} | token={token_id[:12]}...")

    if DRY_RUN:
        print(json.dumps({
            "status": "dry_run",
            "token_id": token_id,
            "side": side,
            "price": price,
            "size": size,
        }))
        return

    if not POLYGON_KEY:
        print(json.dumps({"status": "error", "msg": "No POLYGON_WALLET_PRIVATE_KEY set"}))
        sys.exit(1)

    try:
        from py_clob_client.client import ClobClient
        from py_clob_client.constants import POLYGON
        from py_clob_client.order_builder.constants import BUY
        from py_clob_client.clob_types import OrderArgs

        client = ClobClient(host=CLOB_BASE, key=POLYGON_KEY, chain_id=POLYGON, signature_type=0)

        api_key = os.getenv("POLYMARKET_API_KEY")
        api_secret = os.getenv("POLYMARKET_API_SECRET")
        api_pass = os.getenv("POLYMARKET_API_PASSPHRASE")
        if api_key and api_secret and api_pass:
            from py_clob_client.clob_types import ApiCreds
            client.set_api_creds(ApiCreds(api_key=api_key, api_secret=api_secret, api_passphrase=api_pass))

        order_args = OrderArgs(price=price, size=size, side=BUY, token_id=token_id)
        resp = client.create_and_post_order(order_args)
        print(json.dumps({"status": "ok", "response": str(resp)}))
    except Exception as e:
        print(json.dumps({"status": "error", "msg": str(e)}))
        sys.exit(1)

if __name__ == "__main__":
    if len(sys.argv) < 5:
        print("Usage: trade_exec.py <token_id> <YES|NO> <price> <size_usdc>")
        sys.exit(1)
    token_id = sys.argv[1]
    side     = sys.argv[2].upper()
    price    = float(sys.argv[3])
    size     = float(sys.argv[4])
    execute_trade(token_id, side, price, size)
