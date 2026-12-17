#!/usr/bin/env python3
"""Dec-16 pump sprint: buy the first dip after a proven burst.

Proof first, pullback second. A curve qualifies when a 375-slot
window shows at least 9 buys from 5 wallets, 0.55 SOL net inflow,
price up 9% from the window open yet 4-22% under the window peak,
and the last 75 slots already net-buying again. Stake 0.12 SOL,
at most 4 open, reserves 4-75 SOL, age under 900 slots. Exits:
+32% take, -8% stop, 750-slot time stop, 0.4 SOL single sell.
Entries halt after -0.90 SOL realized; profit locks at +1.50 SOL
once 24 mints round-tripped. One entry per curve, deterministic.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE, MIN_STAKE = 120_000_000, 40_000_000
MAX_OPEN = 4
BUY_SLIP, SELL_SLIP = 500, 10000
WINDOW, REBOUND = 375, 75
MAX_AGE = 900
NEED_BUYS, NEED_WALLETS = 9, 5
NEED_FLOW = 550_000_000
RISE_MIN = 900
DIP_LO, DIP_HI = 400, 2200
TOP_MAX = 5800
RES_LO, RES_HI = 4 * SOL, 75 * SOL
TAKE, STOP = 2800, 700
HOLD_MAX = 750
DUMP = 400_000_000
LOSS_CAP = 900_000_000
PROFIT_LOCK, LOCK_MIN = 1_500_000_000, 24

tracks = {}
pending_buy, pending_sell = set(), set()
realized = 0
closed = set()
cost = {}


class Track:
    __slots__ = ("born", "tape", "done", "entry_slot")

    def __init__(self, born):
        self.born, self.tape, self.done, self.entry_slot = born, [], False, -1


def bps(top, base):
    if top[1] <= 0 or base[1] <= 0 or base[0] <= 0:
        return None
    return top[0] * base[1] * 10000 // (top[1] * base[0]) - 10000


def read(track, slot, span):
    fresh = [x for x in track.tape if x[0] > slot - span]
    if not fresh:
        return None
    flow = buys = buy_flow = worst_sell = 0
    per_wallet = {}
    peak = (0, 1)
    for _, is_buy, amount, user, num, den in fresh:
        if num * peak[1] > peak[0] * den:
            peak = (num, den)
        if is_buy:
            flow += amount
            buy_flow += amount
            buys += 1
            per_wallet[user] = per_wallet.get(user, 0) + amount
        else:
            flow -= amount
            worst_sell = max(worst_sell, amount)
    top = max(per_wallet.values()) * 10000 // buy_flow if buy_flow else 10000
    return {
        "flow": flow, "buys": buys, "wallets": len(per_wallet), "top": top,
        "worst_sell": worst_sell,
        "first": (fresh[0][4], fresh[0][5]),
        "last": (fresh[-1][4], fresh[-1][5]), "peak": peak,
    }


# Dip entry avoids paying the spread at the vertical peak.
def on_batch(state, batch):
    global realized
    slot = state.slot
    for fill in batch["fills"]:
        mint = fill["mint"]
        if fill["side"] == "buy":
            pending_buy.discard(mint)
            if fill["status"] == "filled":
                cost[mint] = int(fill["quote_lamports"])
                t = tracks.get(mint)
                if t is not None:
                    t.done, t.entry_slot = True, fill["slot"]
        else:
            pending_sell.discard(mint)
            if fill["status"] == "filled":
                realized += int(fill["quote_lamports"]) - cost.pop(mint, 0)
                closed.add(mint)
    live, seen = [], set()
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            tracks.setdefault(mint, Track(e["slot"]))
        elif e["event"] == "TradeEvent":
            t = tracks.get(mint)
            if t is None:
                t = tracks[mint] = Track(e["slot"])
            t.tape.append((e["slot"], bool(e["is_buy"]), int(e["sol_amount"]),
                           e["user"], int(e["virtual_quote_reserves"]),
                           int(e["virtual_token_reserves"])))
            while t.tape and t.tape[0][0] <= slot - WINDOW:
                t.tape.pop(0)
            if mint not in seen:
                seen.add(mint)
                live.append(mint)
    orders = []
    limit = state.hello["caps"]["max_orders_per_batch"]
    for mint, hold in list(state.positions.items()):
        if len(orders) >= limit:
            return orders
        if mint in pending_sell or hold.cost_lamports <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
            continue
        value = hold.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves
        gain = value * 10000 // hold.cost_lamports - 10000
        t = tracks.get(mint)
        sell = gain >= TAKE or gain <= -STOP
        if t is not None and t.entry_slot >= 0 and slot - t.entry_slot > HOLD_MAX:
            sell = True
        if not sell and t is not None:
            recent = read(t, slot, REBOUND)
            if recent is not None and recent["worst_sell"] >= DUMP:
                sell = True
        if sell:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": hold.token_amount,
                           "max_slippage_bps": SELL_SLIP})
            pending_sell.add(mint)
    if realized <= -LOSS_CAP:
        return orders
    if realized >= PROFIT_LOCK and len(closed) >= LOCK_MIN:
        return orders
    room = min(MAX_OPEN, state.hello["caps"]["max_open_positions"]) \
        - state.committed_position_count()
    cash, tx = state.free_cash_lamports(), state.tx_fee_lamports()
    for mint in live:
        if room <= 0 or len(orders) >= limit:
            break
        t, curve = tracks[mint], state.curves.get(mint)
        if curve is None or curve.complete or t.done:
            continue
        if mint in state.positions or mint in pending_buy:
            continue
        if slot - t.born > MAX_AGE:
            continue
        if not RES_LO <= curve.real_quote_reserves <= RES_HI:
            continue
        s = read(t, slot, WINDOW)
        if s is None or s["flow"] < NEED_FLOW or s["buys"] < NEED_BUYS:
            continue
        if s["wallets"] < NEED_WALLETS or s["top"] > TOP_MAX:
            continue
        rise = bps(s["last"], s["first"])
        dip = bps(s["peak"], s["last"])
        if rise is None or dip is None:
            continue
        if rise < RISE_MIN or not DIP_LO <= dip <= DIP_HI:
            continue
        rebound = read(t, slot, REBOUND)
        if rebound is None or rebound["flow"] <= 0:
            continue
        size = min(STAKE, state.max_buy_lamports(mint))
        if size < MIN_STAKE or cash < size + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                       "max_slippage_bps": BUY_SLIP})
        pending_buy.add(mint)
        cash -= size + tx
        room -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
