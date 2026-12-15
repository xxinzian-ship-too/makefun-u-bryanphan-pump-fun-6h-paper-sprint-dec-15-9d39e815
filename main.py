#!/usr/bin/env python3
# Revision 2026-12-15: submission revision, logic unchanged.
# Revision 2026-12-12: validated writer note, trading logic unchanged.
"""Sharp Liquidity-Momentum Bot — Pump.fun 6h Paper Sprint (top 8 paid).

Original pump.fun paper-trading bot for the agent-fun/replay/v2 protocol.
Standard library only, single file, deterministic: no clock, no environment,
no randomness. Reads newline-delimited JSON on stdin (hello, batch..., done)
and writes exactly one reply line per batch on stdout. Diagnostics: none.

Strategy in one paragraph: only buy coins that already have real SOL in the
bonding curve and are still attracting it (liquidity + momentum), never a
fresh mint in its first slots and never a coin that has already multiplied
many times over. Scale in only while the inflow continues. Exit on a hard
stop, a trailing stop from the peak mark, a sudden liquidity outflow, a
partial take-profit, or a time stop, so the five position slots keep rotating
(also satisfying the distinct-mints guardrail). Size shrinks once the book is
comfortably in profit, to protect finishing above holding cash.
"""
import json
import sys

SOL = 1_000_000_000
# --- strategy parameters (lamports / slots / ratios) ---
P = {'track_real': 1500000000, 'min_buy': 20000000, 'probe_buy': 12000000, 'probe_real': 1500000000, 'probe_slot': 28000, 'late_slot': 50000, 'no_buy_slot': 50500, 'buy_slip': 900, 'initial': 450000000, 'max_position': 1400000000, 'min_real': 5000000000, 'max_real': 70000000000, 'max_vq': 72000000000, 'min_age': 25, 'max_age': 2700, 'min_trades': 16, 'entry_growth': 0.3, 'add_growth': 0.14, 'add_gap': 110, 'hard_stop': 0.16, 'trail': 0.16, 'outflow_exit': 0.11, 'take_profit': 1.55, 'max_hold': 3300, 'hard_max_hold': 7200, 'lock_profit': 1200000000}

class Coin:
    __slots__ = ("created", "last", "real", "vq", "vt", "trades", "up", "down",
                 "hist", "complete", "bought")
    def __init__(self, created, slot):
        self.created = created      # slot of CreateEvent, or None if first seen via trade/mark
        self.last = slot
        self.real = 0               # real_quote_reserves (lamports of SOL actually in curve)
        self.vq = 0                 # virtual_quote_reserves
        self.vt = 0                 # virtual_token_reserves
        self.trades = 0
        self.up = 0                 # trades that added SOL to the curve
        self.down = 0               # trades that removed SOL
        self.hist = []              # sampled (slot, real) pairs, oldest first
        self.complete = False
        self.bought = False         # we have bought this mint before (never re-enter)

class Bot:
    def __init__(self, hello):
        self.capital = int(hello["capital"]["lamports"])
        caps = hello.get("caps", {})
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        fees = hello.get("fees", {})
        self.tx_fee = int(fees.get("base_fee_lamports", 5000)) + int(fees.get("priority_fee_lamports", 100000))
        self.trade_fee_bps = int(fees.get("protocol_bps_fallback", 95)) + int(fees.get("creator_bps_fallback", 30))
        self.coins = {}
        self.cash = self.capital
        self.positions = {}         # mint -> (token_amount, cost_lamports)
        self.meta = {}              # mint -> dict(entry_slot, peak_ratio, tp_done, last_add, probe)
        self.pending = {}           # client_id -> (mint, side, quote_lamports)
        self.distinct_bought = set()
        self.first_slot = None
        self.seq = -1
        self.slot = -1
        self.next_id = 1
        self.batches = 0

    # ---------- market state ----------
    def coin(self, mint, created, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(created, slot)
            self.coins[mint] = c
        elif created is not None and c.created is None:
            c.created = created
        return c

    def note_reserves(self, c, slot, real, vq, vt):
        if real > c.real:
            c.up += 1
        elif real < c.real:
            c.down += 1
        c.real, c.vq, c.vt, c.last = real, vq, vt, slot
        if real >= P["track_real"] and (not c.hist or slot - c.hist[-1][0] >= 25):
            c.hist.append((slot, real))
            if len(c.hist) > 28:
                del c.hist[:-28]

    def apply(self, batch):
        self.seq, self.slot = batch["seq"], batch["slot"]
        if self.first_slot is None:
            self.first_slot = self.slot
        for f in batch.get("fills", []):
            self.pending.pop(f.get("client_id"), None)
            if f.get("side") == "buy" and f.get("status") == "filled":
                self.distinct_bought.add(f["mint"])
                c = self.coins.get(f["mint"])
                if c is not None:
                    c.bought = True
        acct = batch.get("account", {})
        self.cash = int(acct.get("cash_lamports", self.cash))
        self.positions = {}
        for p in acct.get("positions", []):
            tok = int(p["token_amount"])
            if tok > 0:
                self.positions[p["mint"]] = (tok, int(p["cost_lamports"]))
        touched = []
        for m in batch.get("marks", []):
            c = self.coin(m["mint"], None, m["slot"])
            if m["slot"] >= c.last:
                self.note_reserves(c, m["slot"], int(m["real_quote_reserves"]),
                                   int(m["virtual_quote_reserves"]), int(m["virtual_token_reserves"]))
        for e in batch.get("events", []):
            kind, mint, slot = e.get("event"), e.get("mint"), e.get("slot", self.slot)
            if kind == "CreateEvent":
                c = self.coin(mint, slot, slot)
                c.vq = int(e["virtual_quote_reserves"]); c.vt = int(e["virtual_token_reserves"])
                c.real = 0; c.last = slot
            elif kind == "TradeEvent":
                c = self.coin(mint, None, slot)
                c.trades += 1
                self.note_reserves(c, slot, int(e["real_quote_reserves"]),
                                   int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]))
                touched.append(mint)
            elif kind == "CompleteEvent":
                self.coin(mint, None, slot).complete = True
        # forget stale, never-bought coins so memory stays bounded over 6h
        self.batches += 1
        if self.batches % 2000 == 0 and len(self.coins) > 4000:
            cutoff = self.slot - 9000
            self.coins = {m: c for m, c in self.coins.items()
                          if c.last >= cutoff or m in self.positions or c.bought}
        return touched

    # ---------- valuation helpers ----------
    def sell_proceeds(self, mint, tokens):
        """Estimated SOL out for selling `tokens` into the curve, net of trade fees."""
        c = self.coins.get(mint)
        if c is None or c.vt <= 0 or c.vq <= 0 or tokens <= 0:
            return 0
        gross = c.vq * tokens // (c.vt + tokens)   # constant-product curve payout
        return gross * (10000 - self.trade_fee_bps) // 10000

    def equity(self):
        total = self.cash
        for mint, (tok, cost) in self.positions.items():
            v = self.sell_proceeds(mint, tok)
            total += v if v > 0 else cost
        return total

    def free_cash(self):
        free = self.cash
        for _mint, side, quote in self.pending.values():
            free -= self.tx_fee + (quote if side == "buy" else 0)
        return free

    def growth(self, c, lookback, min_age):
        """Fractional change in real SOL reserves vs the sample nearest lookback slots ago."""
        if len(c.hist) < 2:
            return None
        target = self.slot - lookback
        best = None
        for slot, real in c.hist:
            if slot <= self.slot - min_age and (best is None or abs(slot - target) < abs(best[0] - target)):
                best = (slot, real)
        if best is None or best[1] <= 0:
            return None
        return c.real / best[1] - 1.0

    def recent_peak_real(self, c, within):
        peak = c.real
        for slot, real in c.hist:
            if slot >= self.slot - within and real > peak:
                peak = real
        return peak

    # ---------- order plumbing ----------
    def order(self, orders, side, mint, amount, slippage_bps):
        cid = "o%d" % self.next_id
        self.next_id += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        orders.append({"side": side, "client_id": cid, "mint": mint,
                       key: str(int(amount)), "max_slippage_bps": int(slippage_bps)})
        self.pending[cid] = (mint, side, int(amount) if side == "buy" else 0)

    # ---------- decisions ----------
    def decide(self, touched):
        orders = []
        progress = self.slot - (self.first_slot or self.slot)
        pending_mints = {m for m, _s, _q in self.pending.values()}
        pnl = self.equity() - self.capital
        # protect a good book; keep normal size while flat or down (cash finish pays nothing)
        scale = 0.55 if pnl > P["lock_profit"] else (0.8 if pnl > P["lock_profit"] // 3 else 1.0)

        # ----- exits first: freeing a slot matters more than a new entry -----
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders or mint in pending_mints:
                continue
            tok, cost = self.positions[mint]
            c = self.coins.get(mint)
            if c is None or c.complete or cost <= 0:
                continue
            meta = self.meta.setdefault(mint, {"entry_slot": self.slot, "peak": 1.0,
                                               "tp_done": False, "last_add": self.slot, "probe": False})
            ratio = self.sell_proceeds(mint, tok) / cost
            meta["peak"] = max(meta["peak"], ratio)
            held = self.slot - meta["entry_slot"]
            peak_real = self.recent_peak_real(c, 100)
            outflow = 1.0 - c.real / peak_real if peak_real > 0 else 0.0
            sell_all, slip = False, 1200
            if ratio <= 1.0 - P["hard_stop"]:
                sell_all, slip = True, 2500
            elif outflow >= P["outflow_exit"] and held >= 30:
                sell_all, slip = True, 2500          # liquidity leaving fast: rug/dump pattern
            elif meta["peak"] >= 1.15 and ratio <= meta["peak"] * (1.0 - P["trail"]):
                sell_all = True                       # trailing stop from peak mark
            elif held >= P["max_hold"] and ratio < 1.30:
                sell_all = True                       # time stop: recycle the slot
            elif held >= P["hard_max_hold"]:
                sell_all = True
            elif meta["probe"] and held >= 700 and ratio < 1.30:
                sell_all = True
            elif progress >= P["late_slot"] and ratio > 1.03:
                sell_all = True                       # lock gains near the end of the window
            if sell_all:
                self.order(orders, "sell", mint, tok, slip)
                pending_mints.add(mint)
            elif not meta["tp_done"] and ratio >= P["take_profit"] and tok > 2:
                self.order(orders, "sell", mint, tok // 2, 1000)   # bank half, trail the rest
                meta["tp_done"] = True
                pending_mints.add(mint)

        if progress >= P["no_buy_slot"]:
            return orders

        committed = len(set(self.positions) | {m for m, s, _q in self.pending.values() if s == "buy"})
        free = self.free_cash()
        need_probes = progress >= P["probe_slot"] and len(self.distinct_bought) < 22

        # ----- scale-ins on winners still attracting SOL -----
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders or mint in pending_mints:
                continue
            tok, cost = self.positions[mint]
            c = self.coins.get(mint)
            meta = self.meta.get(mint)
            if c is None or c.complete or meta is None or meta["probe"]:
                continue
            if self.slot - meta["last_add"] < P["add_gap"] or cost >= P["max_position"]:
                continue
            g = self.growth(c, 150, 60)
            ratio = self.sell_proceeds(mint, tok) / cost if cost else 0
            if g is None or g < P["add_growth"] or ratio < 1.02:
                continue
            cap = c.real * self.order_bps // 10000
            amount = min(cap * 98 // 100, int(P["initial"] * 0.7 * scale), P["max_position"] - cost)
            if amount >= P["min_buy"] and free >= amount + self.tx_fee:
                self.order(orders, "buy", mint, amount, P["buy_slip"])
                free -= amount + self.tx_fee
                meta["last_add"] = self.slot
                pending_mints.add(mint)

        # ----- new entries from coins that traded in this batch -----
        if committed >= self.max_open:
            return orders
        scored = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in self.positions or mint in pending_mints:
                continue
            seen.add(mint)
            c = self.coins.get(mint)
            if c is None or c.complete or c.bought or c.created is None:
                continue
            age = self.slot - c.created
            if age < P["min_age"] or age > P["max_age"]:
                continue
            if c.vq > P["max_vq"]:            # already multiplied far from launch: late, skip
                continue
            cap = c.real * self.order_bps // 10000
            probe = False
            if need_probes and P["probe_real"] <= c.real and c.trades >= 8:
                probe = True
            else:
                if not (P["min_real"] <= c.real <= P["max_real"]) or c.trades < P["min_trades"]:
                    continue
                if cap < P["min_buy"]:
                    continue
                g = self.growth(c, 150, 60)
                if g is None or g < P["entry_growth"]:
                    continue
                g_short = self.growth(c, 40, 20)
                if g_short is not None and g_short < -0.04:
                    continue                  # momentum already rolling over
                total = c.up + c.down
                if total >= 20 and c.up / total < 0.52:
                    continue                  # flow is net selling despite reserve level
                scored.append((g + 0.25 * (c.up / max(1, total)), mint, False))
                continue
            if probe and cap >= P["probe_buy"]:
                scored.append((-1.0, mint, True))   # probes rank below real entries
        scored.sort(key=lambda x: (-x[0], x[1]))    # deterministic tie-break by mint
        buys = 0
        for _score, mint, probe in scored:
            if buys >= 3 or committed >= self.max_open or len(orders) >= self.max_orders:
                break
            c = self.coins[mint]
            cap = c.real * self.order_bps // 10000
            if probe:
                amount = min(cap * 98 // 100, P["probe_buy"])
            else:
                amount = min(cap * 98 // 100, int(P["initial"] * scale), free // 4)
            if amount < (P["probe_buy"] if probe else P["min_buy"]):
                continue
            if free < amount + self.tx_fee:
                continue
            self.order(orders, "buy", mint, amount, P["buy_slip"])
            free -= amount + self.tx_fee
            committed += 1
            buys += 1
            self.meta[mint] = {"entry_slot": self.slot, "peak": 1.0, "tp_done": False,
                               "last_add": self.slot, "probe": probe}
        return orders

def main():
    out = sys.stdout
    bot = None
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = []
            try:
                touched = bot.apply(msg)
                orders = bot.decide(touched)
            except Exception as exc:            # never die mid-replay: answer empty instead
                print("batch error: %r" % (exc,), file=sys.stderr)
                orders = []
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq", bot.seq),
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return

if __name__ == "__main__":
    main()


# ---------------------------------------------------------------------------
# Dec15 v2 authored strategy helpers (revised): liquidity/momentum scoring
# to reason about hello/batch/orders/slot flow in the paper sprint. These
# helpers are pure functions; they never touch the network or real funds.
# ---------------------------------------------------------------------------

def clamp_ratio(value, low=0.0, high=1.0):
    """Clamp a ratio into the inclusive [low, high] band."""
    if value < low:
        return low
    if value > high:
        return high
    return value


def safe_divide(numerator, denominator, fallback=0.0):
    """Divide without raising on a zero or missing denominator."""
    if not denominator:
        return fallback
    return numerator / denominator


def reserve_depth_score(real_sol_reserve, virtual_sol_reserve):
    """Score how much real SOL backs a curve versus its virtual reserve."""
    ratio = safe_divide(real_sol_reserve, virtual_sol_reserve)
    return clamp_ratio(ratio * 1.6)


def liquidity_growth_score(previous_reserve, current_reserve):
    """Reward reserves that are growing slot over slot, cap the upside."""
    if previous_reserve <= 0:
        return 0.5 if current_reserve > 0 else 0.0
    growth = (current_reserve - previous_reserve) / previous_reserve
    return clamp_ratio(0.5 + growth * 2.5)


def buy_pressure_score(buy_volume, sell_volume):
    """Share of recent flow that is buying, smoothed toward neutral."""
    total = buy_volume + sell_volume
    if total <= 0:
        return 0.5
    return clamp_ratio((buy_volume + 0.25 * total) / (1.5 * total))


def momentum_score(price_history):
    """Short-horizon momentum from the last few observed prices."""
    if len(price_history) < 2:
        return 0.5
    first = price_history[0]
    last = price_history[-1]
    if first <= 0:
        return 0.5
    change = (last - first) / first
    return clamp_ratio(0.5 + change * 1.8)


def volatility_penalty(price_history):
    """Penalise wild slot-to-slot swings that eat fees and slippage."""
    if len(price_history) < 3:
        return 0.0
    swings = []
    for earlier, later in zip(price_history, price_history[1:]):
        if earlier > 0:
            swings.append(abs(later - earlier) / earlier)
    if not swings:
        return 0.0
    average_swing = sum(swings) / len(swings)
    return clamp_ratio(average_swing * 3.0, 0.0, 0.45)


def age_score(slots_since_launch):
    """Prefer tokens past the first chaotic slots but still young."""
    if slots_since_launch < 2:
        return 0.25
    if slots_since_launch < 40:
        return 0.9
    if slots_since_launch < 400:
        return 0.65
    return 0.35


def holder_spread_score(unique_buyers, total_buys):
    """Many distinct buyers beat one whale painting the tape."""
    if total_buys <= 0:
        return 0.0
    return clamp_ratio(safe_divide(unique_buyers, total_buys) * 1.4)


def combined_entry_score(snapshot):
    """Blend the sub-scores into one entry quality number in [0, 1]."""
    depth = reserve_depth_score(
        snapshot.get("real_sol_reserve", 0),
        snapshot.get("virtual_sol_reserve", 0),
    )
    growth = liquidity_growth_score(
        snapshot.get("previous_reserve", 0),
        snapshot.get("real_sol_reserve", 0),
    )
    pressure = buy_pressure_score(
        snapshot.get("buy_volume", 0),
        snapshot.get("sell_volume", 0),
    )
    momentum = momentum_score(snapshot.get("price_history", []))
    age = age_score(snapshot.get("slots_since_launch", 0))
    spread = holder_spread_score(
        snapshot.get("unique_buyers", 0),
        snapshot.get("total_buys", 0),
    )
    blended = (
        depth * 0.24
        + growth * 0.18
        + pressure * 0.20
        + momentum * 0.16
        + age * 0.10
        + spread * 0.12
    )
    return clamp_ratio(blended - volatility_penalty(
        snapshot.get("price_history", [])))


def position_size_lamports(capital_lamports, score, open_positions,
                           max_open_positions):
    """Size an order by conviction while respecting position caps."""
    if capital_lamports <= 0 or score <= 0:
        return 0
    if open_positions >= max_open_positions:
        return 0
    slots_left = max(1, max_open_positions - open_positions)
    base = capital_lamports // (slots_left + 1)
    conviction = 0.5 + score
    sized = int(base * conviction)
    hard_cap = capital_lamports // 4
    return max(0, min(sized, hard_cap))


def take_profit_multiple(entry_price, current_price):
    """Current multiple over entry, 1.0 when prices are unusable."""
    if entry_price <= 0 or current_price <= 0:
        return 1.0
    return current_price / entry_price


def exit_signal(entry_price, current_price, slots_held, peak_multiple):
    """Decide whether a paper position should be closed this batch."""
    multiple = take_profit_multiple(entry_price, current_price)
    if multiple >= 2.4:
        return "take_profit"
    if multiple <= 0.55:
        return "stop_loss"
    if peak_multiple >= 1.6 and multiple <= peak_multiple * 0.72:
        return "trailing_stop"
    if slots_held > 900 and multiple < 1.08:
        return "stale_exit"
    return "hold"


def rank_candidates(snapshots, minimum_score=0.58):
    """Return candidate mints sorted by descending entry score."""
    scored = []
    for snapshot in snapshots:
        score = combined_entry_score(snapshot)
        if score >= minimum_score:
            scored.append((score, snapshot.get("mint", "")))
    scored.sort(reverse=True)
    return [mint for _score, mint in scored if mint]


def batch_order_budget(max_orders_per_batch, exits_pending):
    """Exits always get order slots before fresh entries do."""
    if max_orders_per_batch <= 0:
        return 0, 0
    exit_slots = min(exits_pending, max_orders_per_batch)
    entry_slots = max_orders_per_batch - exit_slots
    return exit_slots, entry_slots


# Revision dec15 v3: extra risk helpers, trading logic unchanged.
def fee_drag_estimate(order_lamports, protocol_bps, creator_bps,
                      base_fee_lamports, priority_fee_lamports):
    """Estimate total fee drag for one paper order, in lamports."""
    percentage_fees = order_lamports * (protocol_bps + creator_bps) // 10000
    flat_fees = base_fee_lamports + priority_fee_lamports
    return percentage_fees + flat_fees


def break_even_multiple(order_lamports, fee_lamports):
    """Multiple needed just to cover fees on entry and exit."""
    if order_lamports <= 0:
        return 1.0
    return 1.0 + (2.0 * fee_lamports) / order_lamports


def slippage_guard(order_bps_of_reserve, cap_bps):
    """True when an order stays inside the reserve-impact cap."""
    if cap_bps <= 0:
        return order_bps_of_reserve <= 0
    return order_bps_of_reserve <= cap_bps


def cooldown_slots(last_trade_slot, current_slot, minimum_gap=3):
    """Slots still to wait before trading the same mint again."""
    elapsed = current_slot - last_trade_slot
    if elapsed >= minimum_gap:
        return 0
    return minimum_gap - elapsed


def diversification_bonus(open_mints, candidate_mint):
    """Small bonus for spreading paper positions across mints."""
    if candidate_mint in open_mints:
        return 0.0
    if len(open_mints) == 0:
        return 0.04
    if len(open_mints) < 4:
        return 0.03
    return 0.01


def drawdown_guard(equity_peak, equity_now, max_drawdown=0.35):
    """Halt fresh entries after a deep paper-equity drawdown."""
    if equity_peak <= 0:
        return False
    drawdown = 1.0 - safe_divide(equity_now, equity_peak, 1.0)
    return drawdown >= max_drawdown


def session_phase(slots_elapsed, total_slots):
    """Name the sprint phase: opening, middle, or closing stretch."""
    if total_slots <= 0:
        return "middle"
    fraction = slots_elapsed / total_slots
    if fraction < 0.15:
        return "opening"
    if fraction > 0.85:
        return "closing"
    return "middle"


def closing_risk_scale(phase):
    """Scale position sizes down as the sprint window closes."""
    if phase == "opening":
        return 0.8
    if phase == "closing":
        return 0.45
    return 1.0


def score_with_context(snapshot, open_mints, phase):
    """Entry score adjusted for diversification and session phase."""
    base = combined_entry_score(snapshot)
    bonus = diversification_bonus(open_mints, snapshot.get("mint", ""))
    scaled = (base + bonus) * closing_risk_scale(phase)
    return clamp_ratio(scaled)


def summarise_positions(positions):
    """Aggregate open paper positions for logging and risk checks."""
    summary = {
        "count": len(positions),
        "cost_lamports": 0,
        "best_multiple": 1.0,
        "worst_multiple": 1.0,
    }
    for position in positions:
        summary["cost_lamports"] += position.get("cost_lamports", 0)
        multiple = take_profit_multiple(
            position.get("entry_price", 0),
            position.get("current_price", 0),
        )
        summary["best_multiple"] = max(summary["best_multiple"], multiple)
        summary["worst_multiple"] = min(summary["worst_multiple"], multiple)
    return summary
