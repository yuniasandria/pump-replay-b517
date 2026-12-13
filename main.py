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

Robustness: every external field is coerced defensively (types, missing
or null values, alternate field names, huge/non-finite numbers, unhashable
ids, non-dict lines). A malformed batch still gets a valid reply; the
process never exits on bad input.
"""
import json
import math
import sys
from collections import deque
from datetime import datetime, timezone

SOL = 1_000_000_000
TX_FEE = 105_000  # lamports per order, from hello fees when present
MAX_NUM = 1e30    # clamp for any external magnitude (float-safe)


def num(v, default=0.0):
    """Coerce any JSON value to a finite float; junk -> default."""
    if isinstance(v, bool) or v is None:
        return default
    try:
        x = float(v.strip()) if isinstance(v, str) else float(v)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(x):
        return default
    return max(-MAX_NUM, min(MAX_NUM, x))


def u64(v):
    """Coerce to a non-negative int, exact for int/digit-string input."""
    if isinstance(v, bool) or v is None:
        return 0
    if isinstance(v, int):
        return max(0, min(v, 10 ** 30))
    if isinstance(v, str):
        s = v.strip()
        try:
            return max(0, min(int(s), 10 ** 30))
        except ValueError:
            pass
    x = num(v)
    return int(x) if x > 0 else 0


def as_dict(v):
    return v if isinstance(v, dict) else {}


def as_list(v):
    if isinstance(v, (list, tuple)):
        return list(v)
    if isinstance(v, dict):
        return list(v.values())
    return []


def sid(v):
    """Coerce an id (mint/user/client_id) to a hashable string or None."""
    if isinstance(v, str):
        return v if 0 < len(v) <= 4096 else None
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    return None


def first(d, *keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def ts_of(ev):
    """Event timestamp in seconds; accepts s/ms/us numbers and ISO strings."""
    raw = first(ev, "timestamp", "block_time", "ts", "time")
    if isinstance(raw, str) and ("T" in raw or "-" in raw):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, dt.timestamp())
        except (ValueError, OverflowError, OSError):
            return 0.0
    x = num(raw)
    if x > 1e15:
        x /= 1e6
    elif x > 1e12:
        x /= 1e3
    return max(0.0, x)


def price_of(vs, vt):
    if vs <= 0 or vt <= 0:
        return 0.0
    p = vs / vt
    return p if math.isfinite(p) and 0 < p <= 1e9 else 0.0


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
        self.trades = deque(maxlen=4000)  # (ts, is_buy, sol, user)
        self.complete = False
        self.creator_sold = 0.0
        self.hist = deque(maxlen=512)  # (ts, price) sparse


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
        hello = as_dict(hello)
        caps = as_dict(first(hello, "caps", "limits"))
        self.max_pos = int(min(5, max(1, num(caps.get("max_open_positions"), 5) or 5)))
        self.cap_bps = int(min(100, max(1, num(caps.get("max_order_bps_of_real_reserve"), 100) or 100)))
        self.max_orders = int(min(16, max(1, num(caps.get("max_orders_per_batch"), 16) or 16)))
        fees = as_dict(hello.get("fees"))
        self.tx_fee = u64(fees.get("base_fee_lamports")) + u64(fees.get("priority_fee_lamports")) or TX_FEE
        cap_raw = hello.get("capital")
        if isinstance(cap_raw, dict):
            cap_raw = first(cap_raw, "lamports", "amount", "quote_lamports")
        if cap_raw is None:
            cap_raw = first(hello, "capital_lamports", "starting_lamports")
        self.capital = min(u64(cap_raw) or 10 * SOL, 10 ** 15)
        self.mints = {}
        self.pos = {}          # mint -> Pos (our intent; account is truth for size)
        self.pending = {}      # client_id -> (side, mint, amount, batch_no)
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
        self.batch_no = 0

    # ---------- state updates ----------
    def _mint(self, mint, creator, ts, slot):
        m = self.mints.get(mint)
        if m is None:
            m = Mint(mint, creator, ts, slot)
            self.mints[mint] = m
        elif m.creator is None and creator is not None:
            m.creator = creator
        return m

    def _reserves(self, ev, m):
        vs = u64(first(ev, "virtual_sol_reserves", "virtual_quote_reserves"))
        vt = u64(ev.get("virtual_token_reserves"))
        p = price_of(vs, vt)
        if p > 0:
            m.price = p
            if m.peak == 0 or p > m.peak:
                m.peak = p
            if m.trough == 0 or p < m.trough:
                m.trough = p
        rq_raw = first(ev, "real_quote_reserves", "real_sol_reserves")
        if rq_raw is not None:
            m.rq = min(u64(rq_raw) / SOL, 1e7)
        return p

    def on_event(self, ev, slot):
        if not isinstance(ev, dict):
            return
        mint = sid(ev.get("mint"))
        if mint is None:
            return
        kind = ev.get("event")
        kind = kind if isinstance(kind, str) else ""
        ts = ts_of(ev)
        if self.start_ts is None and ts:
            self.start_ts = ts
        if kind == "CreateEvent":
            m = self._mint(mint, sid(first(ev, "creator", "user")), ts, slot)
            self._reserves(ev, m)
            m.last_ts, m.last_slot = ts, slot
        elif kind == "TradeEvent":
            m = self._mint(mint, sid(ev.get("creator")), ts, slot)
            if self._reserves(ev, m) > 0:
                if not m.hist or ts - m.hist[-1][0] >= 15:
                    m.hist.append((ts, m.price))
                    while m.hist and ts - m.hist[0][0] > 1800:
                        m.hist.popleft()
            sol = min(u64(first(ev, "sol_amount", "quote_lamports", "quote_amount")) / SOL, 1e6)
            raw_buy = first(ev, "is_buy", "isBuy")
            is_buy = raw_buy if isinstance(raw_buy, bool) else ev.get("side") == "buy"
            user = sid(ev.get("user"))
            m.trades.append((ts, is_buy, sol, user))
            while m.trades and ts - m.trades[0][0] > 900:
                m.trades.popleft()
            if not is_buy and user is not None and user == m.creator:
                m.creator_sold += sol
            m.last_ts, m.last_slot = ts, slot
        elif kind == "CompleteEvent":
            m = self.mints.get(mint)
            if m:
                m.complete = True

    def on_fills(self, fills):
        for f in as_list(fills):
            if not isinstance(f, dict):
                continue
            cid = sid(f.get("client_id")) or ""
            pend = self.pending.pop(cid, None)
            if pend:
                sides = self.pending_mint.get(pend[1])
                if sides:
                    sides.discard(pend[0])
            if f.get("status") not in ("filled", "success"):
                continue
            mint = sid(f.get("mint"))
            if mint is None:
                continue
            q = u64(first(f, "quote_lamports", "quote_amount"))
            if f.get("side") == "buy":
                self.bought[mint] = self.bought.get(mint, 0) + q
            elif f.get("side") == "sell":
                self.sold[mint] = self.sold.get(mint, 0) + q
                if self.bought.get(mint, 0) >= SOL // 100 and q > 0:
                    self.round_trips.add(mint)

    def _expire_pending(self):
        # A fill that never arrives must not block a mint forever.
        stale = [cid for cid, p in self.pending.items()
                 if self.batch_no - p[3] > 60]
        for cid in stale:
            side, mint = self.pending.pop(cid)[:2]
            sides = self.pending_mint.get(mint)
            if sides:
                sides.discard(side)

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

    @staticmethod
    def positions_of(account):
        raw = account.get("positions")
        rows = []
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, dict):
                    row = dict(v)
                    row.setdefault("mint", k)
                    rows.append(row)
        elif isinstance(raw, (list, tuple)):
            rows = [p for p in raw if isinstance(p, dict)]
        held = {}
        for p in rows:
            mint = sid(p.get("mint"))
            tokens = u64(first(p, "token_amount", "amount", "tokens"))
            if mint is None or tokens <= 0:
                continue
            held[mint] = {"mint": mint, "token_amount": tokens,
                          "cost_lamports": u64(first(p, "cost_lamports", "cost", "quote_lamports"))}
        return held

    def equity(self, account, held):
        cash = u64(first(account, "cash_lamports", "lamports", "balance_lamports", "cash"))
        total = float(cash)
        for mint, p in held.items():
            m = self.mints.get(mint)
            if m and m.price > 0:
                total += min(p["token_amount"] * m.price, MAX_NUM)
            else:
                total += p["cost_lamports"]
        return total, cash

    # ---------- decision ----------
    def decide(self, batch):
        batch = as_dict(batch)
        self.batch_no += 1
        seq = batch.get("seq")
        if not isinstance(seq, (int, float, str)) or isinstance(seq, bool):
            seq = 0
        self.seq = seq
        slot = num(batch.get("slot"))
        events = as_list(batch.get("events"))
        touched = set()
        now = 0.0
        for ev in events:
            try:
                self.on_event(ev, slot)
            except Exception:
                continue
            if isinstance(ev, dict):
                mint = sid(ev.get("mint"))
                if mint is not None:
                    touched.add(mint)
                now = max(now, ts_of(ev))
        try:
            self.on_fills(batch.get("fills"))
        except Exception:
            pass
        self._expire_pending()
        account = as_dict(batch.get("account"))
        held = self.positions_of(account)
        # sync intent with truth
        for mint in list(self.pos):
            if mint not in held and "buy" not in self.pending_mint.get(mint, ()):
                del self.pos[mint]
        if not now:
            now = max([m.last_ts for m in self.mints.values()] or [0.0])
        if self.start_ts is None:
            self.start_ts = now
        elapsed_h = max(0.0, (now - self.start_ts) / 3600.0)
        eq, cash = self.equity(account, held)
        if not math.isfinite(eq) or eq < 0:
            eq = float(self.capital)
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
            amount = num(amount)
            if len(orders) >= self.max_orders or amount <= 0:
                return False
            if side == "buy":
                m = self.mints.get(mint)
                if m is not None and m.rq > 0:
                    # hard guard: never above 0.95% of real reserve
                    amount = min(amount, m.rq * SOL * 0.0095)
                if amount < 1:
                    return False
            tag = seq if isinstance(seq, int) else self.batch_no
            cid = "b%d-%d" % (tag, len(orders))
            o = {"side": side, "client_id": cid, "mint": mint, "max_slippage_bps": slip}
            if side == "buy":
                o["quote_lamports"] = str(int(amount))
            else:
                o["token_amount"] = str(int(amount))
            orders.append(o)
            self.pending[cid] = (side, mint, int(amount), self.batch_no)
            self.pending_mint.setdefault(mint, set()).add(side)
            return True

        # ----- exits first (verify sells: retry while still held) -----
        for mint, p in list(held.items()):
            m = self.mints.get(mint)
            if m is None or m.price <= 0 or m.complete:
                continue
            if "sell" in self.pending_mint.get(mint, ()):
                continue
            tokens = p["token_amount"]
            cost = p["cost_lamports"]
            if tokens <= 0 or cost <= 0:
                continue
            value = tokens * m.price
            if not math.isfinite(value):
                continue
            ratio = value / cost
            pos = self.pos.get(mint)
            if pos is None:
                pos = Pos(mint, now)
                self.pos[mint] = pos
            pos.peak_ratio = max(pos.peak_ratio, ratio)
            age = now - pos.entry_ts
            # flow is only consulted by stall-flow and the pyramid add;
            # compute it lazily so a huge tape cannot make exits O(n^2)
            buy90 = sell90 = 0.0
            buyers90 = 0
            if (age > 540 and ratio < 1.04) or (
                    not self.locked and pos.adds < 5 and ratio >= 1.08
                    and m.price >= pos.last_add_price * 1.07
                    and 18 <= m.rq <= 80 and cost < 0.24 * eq):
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
            for mint_id in sorted(touched):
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
                # cheap lane-range pre-filter before any flow scan:
                # grad needs rq 25-78, dip 8-45, pace 4-70
                if not (8 <= m.rq <= 78 or (pace_relax and 4 <= m.rq <= 70)):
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
                if lane and math.isfinite(score):
                    cands.append((score, lane, m))
            cands.sort(key=lambda x: (-x[0], x[2].mint))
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
            if len(self.mints) > 8000:
                oldest = sorted((m.last_ts, k) for k, m in self.mints.items()
                                if k not in held)
                for _, k in oldest[:len(self.mints) - 8000]:
                    del self.mints[k]
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = None
    out = sys.stdout
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    for raw in stream:
        try:
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            kind = msg.get("type")
            kind = kind.lower() if isinstance(kind, str) else ""
            if kind == "hello" or (not kind and ("caps" in msg or "capital" in msg)):
                bot = Bot(msg)
            elif kind in ("done", "end"):
                break
            elif kind == "batch" or "events" in msg or "account" in msg:
                if bot is None:
                    bot = Bot({})
                try:
                    reply = bot.decide(msg)
                except Exception:
                    seq = msg.get("seq")
                    if not isinstance(seq, (int, float, str)) or isinstance(seq, bool):
                        seq = 0
                    reply = {"type": "reply", "seq": seq, "orders": []}
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()
        except BrokenPipeError:
            return
        except Exception:
            continue


if __name__ == "__main__":
    main()
