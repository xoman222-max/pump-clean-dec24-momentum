"""Entry point: mature-momentum pyramid bot for pumpfun-replay/v2.

Run by the grader as ``python3 -P -s main.py``; speaks agent-fun/replay/v2 on
stdin/stdout through the vendored shim. Strategy logic lives in strategy.py.
Deterministic: no clock, no randomness, no network.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import makefun_bot  # noqa: E402
from strategy import Strategy  # noqa: E402

strategy = Strategy()

BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 10000


def on_batch(state, batch):
    want = set(state.positions) | set(strategy.probe_pool)
    want.update(e["mint"] for e in batch["events"])
    curves = {}
    for mint in want:
        c = state.curves.get(mint)
        if c is None:
            continue
        curves[mint] = (c.virtual_quote_reserves, c.virtual_token_reserves,
                        c.real_quote_reserves, c.real_token_reserves,
                        c.complete, c.created_slot if c.created_slot is not None else batch["slot"])
    positions = {mint: (h.token_amount, h.cost_lamports)
                 for mint, h in state.positions.items()}
    pending = [p.order for p in state.pending.values()]
    orders = strategy.on_batch(batch["slot"], batch["events"], positions,
                               state.cash, pending, curves)
    out = []
    for o in orders:
        if o["side"] == "buy":
            out.append({"side": "buy", "mint": o["mint"],
                        "quote_lamports": o["quote_lamports"],
                        "max_slippage_bps": BUY_SLIPPAGE_BPS})
        else:
            out.append({"side": "sell", "mint": o["mint"],
                        "token_amount": o["token_amount"],
                        "max_slippage_bps": SELL_SLIPPAGE_BPS})
    return out


if __name__ == "__main__":
    makefun_bot.run(on_batch)
