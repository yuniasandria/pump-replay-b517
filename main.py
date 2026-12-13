#!/usr/bin/env python3
"""Patient two-lane pump.fun paper-replay bot (agent-fun/replay/v2).

Protocol: hello once, then batch {seq, slot, events, marks, fills, account}
per slot; one reply {seq, orders} per batch; done ends the run.

Design, from the dev board's paid ranks (broad mints, 68-286 fills, DD
2-11%) and race lessons R1-R7 adapted to a 6h unseen final window:
  Lane A graduation momentum: deep real reserve (25-78 SOL) still taking
    net inflow from many distinct buyers; pyramid only on confirmed new
    highs while flow persists (earned size, never averaging a loser).
  Lane B dipped depth: reserve 8-45 SOL, price 18-45% under its peak,
    already rebounding off the trough with crowd inflow; creator-sell veto.
Exits bank profit in stages (40% at +30%), then trail 12% under the peak
ratio; hard stop -14%, stall rotation frees the 5 slots, near-completion
harvest sells into strength. Equity profit lock: once net is large, a
give-back of a quarter of peak profit stops new risk (R1), while the
guardrail pacer still guarantees >=20 round trips of >=0.01 SOL.
Deterministic, stdlib only, no network.
"""
import json
import sys
from collections import deque

SOL = 1_000_000_000
TX_FEE = 105_000  # lamports per order, from hello fees when present


def u64(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


class Mint:
    __slots__ = ("mint", "creator", "born_ts", "born_slot", "price", "peak",
                 "trough", "rq", "last_ts", "last_slot", "trades", "complete",
                 "creator_sold", "hist")

    def __init__(self, mint, creator, ts, slot):
        self.mint = mint
        self.creator = creator
        self.born_ts = ts
        self.born_slot = slot
        self.price = 0.0
        self.peak = 0.0
        self.trough = 0.0
        self.rq = 0.0  # real quote reserve, SOL
        self.last_ts = ts
        self.last_slot = slot
        self.trades = deque()  # (ts, is_buy, sol, user)
        self.complete = False
        self.creator_sold = 0.0
        self.hist = deque()  # (ts, price) sparse


class Pos:
    __slots__ = ("mint", "entry_ts", "peak_ratio", "banked", "adds", "last_add_price")

    def __init__(self, mint, ts):
        self.mint = mint
        self.entry_ts = ts
        self.peak_ratio = 1.0
        self.banked = False
        self.adds = 0
        self.last_add_price = 0.0


class Bot:
    def __init__(self, hello):
        caps = hello.get("caps") or {}
        self.max_pos = int(caps.get("max_open_positions") or 5)
        self.cap_bps = int(caps.get("max_order_bps_of_real_reserve") or 100)
        self.max_orders = int(caps.get("max_orders_per_batch") or 16)
        fees = hello.get("fees") or {}
        self.tx_fee = u64(fees.get("base_fee_lamports")) + u64(fees.get("priority_fee_lamports")) or TX_FEE
        self.capital = u64((hello.get("capital") or {}).get("lamports")) or 10 * SOL
        self.mints = {}
        self.pos = {}          # mint -> Pos (our intent; account is truth for size)
        self.pending = {}      # client_id -> (side, mint, amount)
        self.pending_mint = {}  # mint -> set of sides pending
        self.round_trips = set()
        self.bought = {}       # mint -> lamports bought filled
        self.sold = {}
        self.entries = {}      # mint -> count of entries
        self.cooldown = {}     # mint -> ts until
        self.start_ts = None
        self.peak_equity = float(self.capital)
        self.entry_times = deque()
        self.locked = False
        self.seq = 0

    # ---------- state updates ----------
    def _mint(self, mint, creator, ts, slot):
        m = self.mints.get(mint)
        if m is None:
            m = Mint(mint, creator, ts, slot)
            self.mints[mint] = m
        return m

    def on_event(self, ev, slot):
        kind = ev.get("event")
        mint = ev.get("mint")
        if not mint:
            return
        ts = ev.get("timestamp") or ev.get("block_time") or 0
        if self.start_ts is None and ts:
            self.start_ts = ts
        if kind == "CreateEvent":
            m = self._mint(mint, ev.get("creator") or ev.get("user"), ts, slot)
            vs = u64(ev.get("virtual_sol_reserves")) or u64(ev.get("virtual_quote_reserves"))
            vt = u64(ev.get("virtual_token_reserves"))
            if vs and vt:
                m.price = vs / vt
                m.peak = m.trough = m.price
            m.rq = u64(ev.get("real_quote_reserves")) / SOL
            m.last_ts, m.last_slot = ts, slot
        elif kind == "TradeEvent":
            m = self._mint(mint, ev.get("creator"), ts, slot)
            vs = u64(ev.get("virtual_sol_reserves")) or u64(ev.get("virtual_quote_reserves"))
            vt = u64(ev.get("virtual_token_reserves"))
            if vs and vt:
                m.price = vs / vt
                if m.peak == 0 or m.price > m.peak:
                    m.peak = m.price
                if m.trough == 0 or m.price < m.trough:
                    m.trough = m.price
                if not m.hist or ts - m.hist[-1][0] >= 15:
                    m.hist.append((ts, m.price))
                    while m.hist and ts - m.hist[0][0] > 1800:
                        m.hist.popleft()
            m.rq = (u64(ev.get("real_quote_reserves")) or u64(ev.get("real_sol_reserves"))) / SOL
            sol = u64(ev.get("sol_amount")) / SOL
            is_buy = bool(ev.get("is_buy"))
            m.trades.append((ts, is_buy, sol, ev.get("user")))
            while m.trades and ts - m.trades[0][0] > 900:
                m.trades.popleft()
            if not is_buy and ev.get("user") and ev.get("user") == m.creator:
                m.creator_sold += sol
            m.last_ts, m.last_slot = ts, slot
        elif kind == "CompleteEvent":
            m = self.mints.get(mint)
            if m:
                m.complete = True

    def on_fills(self, fills):
        for f in fills or []:
            cid = f.get("client_id") or ""
            pend = self.pending.pop(cid, None)
            if pend:
                sides = self.pending_mint.get(pend[1])
                if sides:
                    sides.discard(pend[0])
            if f.get("status") != "filled":
                continue
            mint = f.get("mint")
            q = u64(f.get("quote_lamports"))
            if f.get("side") == "buy":
                self.bought[mint] = self.bought.get(mint, 0) + q
            else:
                self.sold[mint] = self.sold.get(mint, 0) + q
                if self.bought.get(mint, 0) >= SOL // 100 and q > 0:
                    self.round_trips.add(mint)

    # ---------- helpers ----------
    def flow(self, m, now, window):
        buy = sell = 0.0
        buyers = set()
        for ts, is_buy, sol, user in m.trades:
            if now - ts > window:
                continue
            if is_buy:
                buy += sol
                if user:
                    buyers.add(user)
            else:
                sell += sol
        return buy, sell, len(buyers)

    def price_ago(self, m, now, ago):
        target = now - ago
        best = None
        for ts, p in m.hist:
            if ts <= target:
                best = p
            else:
                break
        return best

    def equity(self, account):
        cash = u64(account.get("cash_lamports"))
        total = float(cash)
        for p in account.get("positions") or []:
            m = self.mints.get(p.get("mint"))
            if m and m.price > 0:
                total += u64(p.get("token_amount")) * m.price
            else:
                total += u64(p.get("cost_lamports"))
        return total, cash

    # ---------- decision ----------
    def decide(self, batch):
        slot = batch.get("slot") or 0
        seq = batch.get("seq") or 0
        self.seq = seq
        touched = set()
        for ev in batch.get("events") or []:
            self.on_event(ev, slot)
            if ev.get("mint"):
                touched.add(ev["mint"])
        self.on_fills(batch.get("fills"))
        account = batch.get("account") or {}
        held = {p["mint"]: p for p in account.get("positions") or [] if u64(p.get("token_amount")) > 0}
        # sync intent with truth
        for mint in list(self.pos):
            if mint not in held and "buy" not in self.pending_mint.get(mint, ()):
                del self.pos[mint]
        now = 0
        for ev in batch.get("events") or []:
            now = max(now, ev.get("timestamp") or 0)
        if not now:
            now = max([m.last_ts for m in self.mints.values()] or [0])
        if self.start_ts is None:
            self.start_ts = now
        elapsed_h = max(0.0, (now - self.start_ts) / 3600.0)
        eq, cash = self.equity(account)
        self.peak_equity = max(self.peak_equity, eq)
        net = eq - self.capital
        peak_net = self.peak_equity - self.capital
        # R1 profit lock: big net, quarter of peak profit given back -> no new risk
        if peak_net > 2.5 * SOL and net < 0.72 * peak_net:
            self.locked = True
        size_scale = 1.0
        if peak_net > 1.2 * SOL and net < 0.8 * peak_net:
            size_scale = 0.5

        orders = []

        def add_order(side, mint, amount, slip):
            if len(orders) >= self.max_orders or amount <= 0:
                return False
            cid = "b%d-%d" % (seq, len(orders))
            o = {"side": side, "client_id": cid, "mint": mint, "max_slippage_bps": slip}
            if side == "buy":
                o["quote_lamports"] = str(int(amount))
            else:
                o["token_amount"] = str(int(amount))
            orders.append(o)
            self.pending[cid] = (side, mint, int(amount))
            self.pending_mint.setdefault(mint, set()).add(side)
            return True

        # ----- exits first (verify sells: retry while still held) -----
        for mint, p in list(held.items()):
            m = self.mints.get(mint)
            if m is None or m.price <= 0 or m.complete:
                continue
            if "sell" in self.pending_mint.get(mint, ()):
                continue
            tokens = u64(p.get("token_amount"))
            cost = u64(p.get("cost_lamports"))
            if tokens <= 0 or cost <= 0:
                continue
            value = tokens * m.price
            ratio = value / cost
            pos = self.pos.get(mint)
            if pos is None:
                pos = Pos(mint, now)
                self.pos[mint] = pos
            pos.peak_ratio = max(pos.peak_ratio, ratio)
            age = now - pos.entry_ts
            buy90, sell90, buyers90 = self.flow(m, now, 90)
            reason = None
            frac = 1.0
            if ratio <= 0.86:
                reason = "stop"
            elif m.rq >= 80 and ratio > 1.05:
                reason, frac = "completion-harvest", 0.7
            elif ratio >= 1.30 and not pos.banked:
                reason, frac = "bank", 0.4
                pos.banked = True
            elif pos.peak_ratio >= 1.30 and ratio <= pos.peak_ratio * 0.88:
                reason = "trail"
            elif ratio >= 2.4:
                reason, frac = "moon-bank", 0.6
            elif age > 1500:
                reason = "max-hold"
            elif age > 540 and ratio < 1.04 and buy90 < sell90:
                reason = "stall-flow"
            elif age > 900 and ratio < 1.02:
                reason = "stall"
            if reason:
                amt = int(tokens * frac)
                if amt > 0 and add_order("sell", mint, amt, 900):
                    if frac >= 1.0:
                        self.cooldown[mint] = now + 600
                continue
            # pyramid add: only into confirmed strength with live inflow
            if (not self.locked and pos.adds < 5 and ratio >= 1.08
                    and m.price >= pos.last_add_price * 1.07
                    and 18 <= m.rq <= 80 and buy90 - sell90 >= 0.7
                    and buyers90 >= 6 and cost < 0.24 * eq):
                cap = m.rq * SOL * (self.cap_bps / 10000.0) * 0.95
                want = min(0.55 * SOL * size_scale, cap, cash * 0.3, 0.26 * eq - cost)
                if want >= 0.08 * SOL and add_order("buy", mint, want, 700):
                    pos.adds += 1
                    pos.last_add_price = m.price
                    cash -= want

        # ----- entries -----
        open_slots = self.max_pos - len(held) - sum(
            1 for s in self.pending_mint.values() if "buy" in s)
        guardrail_need = len(self.round_trips) < 20
        pace_relax = guardrail_need and elapsed_h > 3.2
        while self.entry_times and now - self.entry_times[0] > 3600:
            self.entry_times.popleft()
        hourly_cap = 20 if pace_relax else 14
        if (open_slots > 0 and cash > 0.15 * SOL and len(self.entry_times) < hourly_cap
                and not (self.locked and not pace_relax)):
            cands = []
            for mint_id in touched:
                m = self.mints.get(mint_id)
                if m is None:
                    continue
                if m.complete or m.price <= 0 or m.mint in held:
                    continue
                if "buy" in self.pending_mint.get(m.mint, ()):
                    continue
                if now - m.last_ts > 120 or self.cooldown.get(m.mint, 0) > now:
                    continue
                if self.entries.get(m.mint, 0) >= 2:
                    continue
                age = now - m.born_ts
                if age < 45 or age > 5400:
                    continue
                if m.creator_sold > 0.6:
                    continue
                buy90, sell90, buyers90 = self.flow(m, now, 90)
                buy300, sell300, buyers300 = self.flow(m, now, 300)
                net90 = buy90 - sell90
                lane = None
                score = 0.0
                dip = 1.0 - m.price / m.peak if m.peak > 0 else 0.0
                rebound = m.price / m.trough - 1.0 if m.trough > 0 else 0.0
                p300 = self.price_ago(m, now, 300)
                rise300 = m.price / p300 - 1.0 if p300 else 0.0
                if (25 <= m.rq <= 78 and net90 >= 1.4 and buyers90 >= 10
                        and buy90 >= 2.0 * max(sell90, 0.01) and rise300 >= 0.05):
                    lane = "grad"
                    score = net90 + buyers90 * 0.15 + m.rq * 0.02
                elif (8 <= m.rq <= 45 and 0.18 <= dip <= 0.48 and rebound >= 0.06
                        and net90 >= 0.7 and buyers300 >= 14
                        and buy300 >= 1.5 * max(sell300, 0.01)):
                    lane = "dip"
                    score = net90 * 1.4 + buyers300 * 0.06 + dip
                elif pace_relax and 4 <= m.rq <= 70 and net90 >= 0.25 and buyers90 >= 5:
                    lane = "pace"
                    score = net90
                if lane:
                    cands.append((score, lane, m))
            cands.sort(key=lambda x: -x[0])
            for score, lane, m in cands[:open_slots]:
                cap = m.rq * SOL * (self.cap_bps / 10000.0) * 0.95
                base = {"grad": 0.42, "dip": 0.30, "pace": 0.12}[lane] * SOL
                want = min(base * size_scale, cap, cash * 0.35)
                if want < 0.05 * SOL:
                    continue
                if add_order("buy", m.mint, want, 800):
                    self.pos[m.mint] = Pos(m.mint, now)
                    self.pos[m.mint].last_add_price = m.price
                    self.entries[m.mint] = self.entries.get(m.mint, 0) + 1
                    self.entry_times.append(now)
                    cash -= want

        # prune stale unheld mints to bound state
        if len(self.mints) > 4000:
            stale = [k for k, m in self.mints.items()
                     if k not in held and now - m.last_ts > 1800]
            for k in stale:
                del self.mints[k]
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            reply = bot.decide(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
