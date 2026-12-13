#!/usr/bin/env python3
"""Synthetic bonding-curve tape simulator for local validation only.

Generates pump.fun-like coins (virtual reserves 30 SOL / 1.073e15 token
units, real reserve = net external inflow), external traders with regime
momentum, runs the Bot from main.py through hello/batch/orders/fills with
2-batch latency, 1.25% curve fees, tx fee, 1% reserve buy cap, 5 positions.
Scenarios are stress shapes, not a forecast of the unseen final window.
"""
import math
import random
import statistics
import sys

sys.path.insert(0, ".")
from main import Bot, SOL

FEE = 0.0125
TX = 105_000


class Coin:
    def __init__(self, rng, idx, ts, quality):
        self.mint = "M%04d" % idx
        self.creator = "C%04d" % idx
        self.vs = 30.0
        self.vt = 1.073e15
        self.rq = 0.0
        self.born = ts
        self.quality = quality  # drift regime strength
        self.momentum = 0.0
        self.alive = True
        self.users = ["u%d" % rng.randrange(4000) for _ in range(60)]

    @property
    def price(self):
        return self.vs * SOL / self.vt  # lamports per token unit


def run(seed, scenario, hours=6.0):
    rng = random.Random(seed)
    bot = Bot({"caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                        "max_orders_per_batch": 16},
               "capital": {"lamports": str(10 * SOL)},
               "fees": {"base_fee_lamports": "5000", "priority_fee_lamports": "100000"}})
    cash = 10.0 * SOL
    positions = {}  # mint -> [tokens, cost]
    coins = {}
    pending = []  # (resolve_step, order)
    fills_next = []
    step_s = 10
    steps = int(hours * 3600 / step_s)
    t0 = 1_700_000_000
    idx = 0
    equity_curve = []
    n_fills = 0
    for step in range(steps):
        ts = t0 + step * step_s
        events = []
        # births
        birth_rate = {"mixed": 0.20, "bounce": 0.26, "hostile": 0.18, "chop": 0.16}[scenario]
        while rng.random() < birth_rate:
            idx += 1
            q = rng.random()
            if scenario == "bounce":
                quality = 1.6 if q > 0.82 else (0.5 if q > 0.5 else -0.4)
            elif scenario == "hostile":
                quality = 1.2 if q > 0.93 else -0.7
            elif scenario == "chop":
                quality = 0.05
            else:
                quality = 1.5 if q > 0.88 else (0.45 if q > 0.55 else -0.5)
            c = Coin(rng, idx, ts, quality)
            coins[c.mint] = c
            events.append({"event": "CreateEvent", "mint": c.mint, "creator": c.creator,
                           "user": c.creator, "timestamp": ts,
                           "virtual_sol_reserves": str(int(c.vs * SOL)),
                           "virtual_token_reserves": str(int(c.vt)),
                           "real_quote_reserves": "0"})
        # external trades
        for c in list(coins.values()):
            if not c.alive:
                continue
            age = ts - c.born
            if age > 5400 or c.rq > 86:
                if c.rq > 86:
                    events.append({"event": "CompleteEvent", "mint": c.mint, "timestamp": ts})
                    if c.mint in positions:
                        tok, cost = positions.pop(c.mint)
                        proceeds = tok * c.price * (1 - FEE)
                        cash += proceeds
                        fills_next.append({"client_id": "_complete_0", "mint": c.mint, "side": "sell",
                                           "status": "filled", "quote_lamports": str(int(proceeds)),
                                           "token_amount": str(int(tok))})
                c.alive = False
                continue
            c.momentum = 0.92 * c.momentum + rng.gauss(0, 0.25) + c.quality * 0.06 * math.exp(-age / 1800)
            n = rng.randrange(0, 4) if c.rq > 1 else rng.randrange(0, 2)
            for _ in range(n):
                p_buy = 0.5 + 0.28 * math.tanh(c.momentum)
                if scenario == "chop":
                    p_buy = 0.5 + 0.1 * math.sin(age / 240.0)
                is_buy = rng.random() < p_buy
                amt = min(rng.expovariate(1 / 0.35), 2.5)  # SOL
                user = rng.choice(c.users)
                if is_buy:
                    net = amt * (1 - FEE)
                    tok_out = c.vt * net / (c.vs + net)
                    c.vs += net; c.vt -= tok_out; c.rq += net
                    sol_amt = amt
                else:
                    if c.rq < 0.05:
                        continue
                    sol_out = min(amt, c.rq * 0.4)
                    gross = sol_out / (1 - FEE)
                    tok_in = c.vt * gross / max(c.vs - gross, 1.0)
                    c.vs -= gross; c.vt += tok_in; c.rq -= sol_out
                    sol_amt = sol_out
                events.append({"event": "TradeEvent", "mint": c.mint, "creator": c.creator,
                               "user": user, "timestamp": ts, "is_buy": is_buy,
                               "sol_amount": str(int(sol_amt * SOL)),
                               "virtual_sol_reserves": str(int(c.vs * SOL)),
                               "virtual_token_reserves": str(int(c.vt)),
                               "real_quote_reserves": str(int(max(c.rq, 0) * SOL))})
        # resolve pending orders (latency 2 steps)
        fills = fills_next
        fills_next = []
        still = []
        for resolve, o in pending:
            if resolve > step:
                still.append((resolve, o)); continue
            c = coins.get(o["mint"])
            cash -= TX
            if c is None or not c.alive and o["side"] == "buy":
                fills.append({"client_id": o["client_id"], "mint": o["mint"], "side": o["side"],
                              "status": "rejected", "quote_lamports": "0", "token_amount": "0"})
                continue
            if rng.random() < 0.02:
                fills.append({"client_id": o["client_id"], "mint": o["mint"], "side": o["side"],
                              "status": "failed", "quote_lamports": "0", "token_amount": "0"})
                continue
            if o["side"] == "buy":
                quote = int(o["quote_lamports"])
                if quote > cash or (o["mint"] not in positions and len(positions) >= 5):
                    fills.append({"client_id": o["client_id"], "mint": o["mint"], "side": "buy",
                                  "status": "rejected", "quote_lamports": "0", "token_amount": "0"})
                    continue
                net_sol = quote / SOL * (1 - FEE)
                tok = c.vt * net_sol / (c.vs + net_sol)
                c.vs += net_sol; c.vt -= tok; c.rq += net_sol
                cash -= quote
                p = positions.setdefault(o["mint"], [0.0, 0.0])
                p[0] += tok; p[1] += quote
                n_fills += 1
                fills.append({"client_id": o["client_id"], "mint": o["mint"], "side": "buy",
                              "status": "filled", "quote_lamports": str(quote),
                              "token_amount": str(int(tok))})
            else:
                tok = min(float(o["token_amount"]), positions.get(o["mint"], [0, 0])[0])
                if tok <= 0:
                    fills.append({"client_id": o["client_id"], "mint": o["mint"], "side": "sell",
                                  "status": "rejected", "quote_lamports": "0", "token_amount": "0"})
                    continue
                gross_sol = c.vs * tok / (c.vt + tok)
                proceeds = gross_sol * (1 - FEE) * SOL
                c.vs -= gross_sol; c.vt += tok; c.rq = max(0.0, c.rq - gross_sol)
                cash += proceeds
                p = positions[o["mint"]]
                frac = tok / p[0] if p[0] else 1.0
                p[0] -= tok; p[1] *= (1 - frac)
                if p[0] <= 1:
                    del positions[o["mint"]]
                n_fills += 1
                fills.append({"client_id": o["client_id"], "mint": o["mint"], "side": "sell",
                              "status": "filled", "quote_lamports": str(int(proceeds)),
                              "token_amount": str(int(tok))})
        pending = still
        account = {"cash_lamports": str(int(cash)),
                   "positions": [{"mint": m, "token_amount": str(int(v[0])),
                                  "cost_lamports": str(int(v[1]))} for m, v in positions.items()]}
        batch = {"type": "batch", "seq": step, "slot": step * 25, "events": events,
                 "marks": [], "fills": fills, "account": account}
        reply = bot.decide(batch)
        for o in reply["orders"]:
            pending.append((step + 2, o))
        if step % 360 == 0:
            eq = cash + sum(v[0] * coins[m].price for m, v in positions.items() if m in coins)
            equity_curve.append(eq / SOL)
        if step % 600 == 599:
            coins = {m: c for m, c in coins.items() if c.alive or m in positions}
    # flatten
    for m, v in list(positions.items()):
        if m in coins:
            cash += v[0] * coins[m].price * (1 - FEE)
    net = cash / SOL - 10.0
    peak = 10.0; dd = 0.0
    for e in equity_curve:
        peak = max(peak, e); dd = max(dd, (peak - e) / peak if peak else 0)
    rets = [(equity_curve[i] - equity_curve[i-1]) for i in range(1, len(equity_curve))]
    sharpe = (statistics.mean(rets) / statistics.pstdev(rets)) if len(rets) > 2 and statistics.pstdev(rets) > 0 else 0.0
    return {"net": net, "fills": n_fills, "mints": len(bot.round_trips),
            "dd": dd, "sharpe_h": sharpe, "ppt": net / max(n_fills, 1)}


if __name__ == "__main__":
    for scenario in ["mixed", "bounce", "hostile", "chop"]:
        rows = [run(1000 + s, scenario) for s in range(3)]
        for i, r in enumerate(rows):
            print("%s seed%d net %+.3f SOL fills %d trips %d DD %.1f%% sharpeH %.2f ppt %+.4f"
                  % (scenario, i, r["net"], r["fills"], r["mints"], r["dd"] * 100,
                     r["sharpe_h"], r["ppt"]))
        nets = sorted(r["net"] for r in rows)
        print("%s median net %+.3f  worst %+.3f  median trips %d" %
              (scenario, nets[1], nets[0], sorted(r["mints"] for r in rows)[1]))
