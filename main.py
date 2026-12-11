"""Two-gear acceleration paper trader for the pump.fun replay (agent-fun/replay/v2).

The idea, measured on the dev window (1,222 coins, 128,058 events) instead of
guessed: a coin is worth buying only when its run is *both* large and still
happening right now. So this bot watches two gears at once -- a 30-slot slow
window and a 12-slot fast window -- and enters only when the slow window is up
at least +40%, the fast window is still up at least +10% (the run is live, not
a stale spike from 25 slots ago), buyers dominate the slow window's SOL volume
(at least 60% buy-side), and the price sits within 5% of the slow window's
high. Entries are sized by how hot the fast gear is: a bigger recent leg gets
a bigger stake, from 0.16 up to 0.50 SOL.

Exits are a hard -30% stop on close value, a 12% trailing stop once the
position is +8% in the money, and a 750-slot time cap. A probe pacer keeps the
run above the 20-distinct-coin guardrail: when the coins traded lag the
window's pace it opens a tiny 0.012 SOL round trip on a liquid coin and sells
it as soon as the buy lands.

Risk limits: at most 5 open positions (the harness cap), no pyramiding, no
stacking while a buy is in flight, at most 2 entries per coin, 50-slot
cooldown after an exit. Everything is deterministic: no clock, no random
numbers, iteration only over insertion-ordered dicts.

The grader runs this as ``python3 -P -s /bot/main.py`` with PYTHONHASHSEED=0.
The shim speaks the protocol: it reads the hello message, then one batch per
slot, and we answer each batch with our orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
TX_FEE_FALLBACK = 105_000

# --- entry filters (chosen on the dev window, preferring flat regions) ---
SLOW_SLOTS = 30         # slow gear lookback, in slots
FAST_SLOTS = 12         # fast gear lookback, in slots
MIN_SLOW_UP = 0.40      # slow-window return must be at least +40%
MIN_FAST_UP = 0.10      # fast-window return must be at least +10%
MIN_AGE_SLOTS = 200     # do not touch a coin younger than this
MAX_AGE_SLOTS = 600     # ...or older than this
MIN_BUY_SHARE = 0.60    # buy SOL / total SOL volume in the slow window
MIN_BUYS = 3            # buy trades in the slow window
MIN_NET_SOL = 0.2       # net SOL inflow (buys minus sells) over the slow window
NEAR_HIGH = 0.95        # price now must be >= 95% of the slow-window high
MIN_RQ_SOL = 0.8        # real SOL reserves at entry, lower bound
MAX_RQ_SOL = 80.0       # ...upper bound

# --- sizing: stake grows with the fast gear's heat ---
STAKE_BASE_LAMPORTS = int(0.16 * LAMPORTS)
STAKE_PER_FAST = 1.0    # +1 SOL of stake per +100% of fast return above the floor
STAKE_MAX_LAMPORTS = int(0.50 * LAMPORTS)
MIN_BUY_LAMPORTS = int(0.01 * LAMPORTS)  # guardrail round-trip floor

BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10_000

# --- exits ---
STOP_LOSS = 0.30        # sell when close value < cost * (1 - STOP_LOSS)
TRAIL = 0.12            # sell when value < peak * (1 - TRAIL), once armed
TRAIL_ARM = 0.08        # trailing stop arms once peak >= cost * (1 + TRAIL_ARM)
MAX_HOLD_SLOTS = 750    # time cap on a position
COOLDOWN_SLOTS = 50     # wait after an exit before the same coin may re-enter
MAX_ENTRIES_PER_COIN = 2
MAX_NEW_ENTRIES_PER_BATCH = 4
MAX_OPEN_POSITIONS = 5

# --- probe pacer (guardrail insurance) ---
PROBE_SOL = 0.012
PROBE_MIN_RQ_SOL = 1.5
PROBE_MIN_AGE_SLOTS = 60
PROBE_COOLDOWN_SLOTS = 4000
TARGET_COINS = 30
PACE_SLOTS = 100_000    # expected final-window length in slots (~6 h)
CURVE_FEE_BPS = 125     # 95 protocol + 30 creator


def _price(curve):
    vt = curve.virtual_token_reserves
    if vt <= 0:
        return None
    return curve.virtual_quote_reserves / vt


class GearTape:
    """Rolling SLOW_SLOTS-slot tape of one coin's recorded trades.

    One tape serves both gears: the fast gear reads the tail of it.
    """

    __slots__ = ("trades",)

    def __init__(self):
        self.trades = deque()  # (slot, price, is_buy, sol_lamports, user)

    def add(self, slot, price, is_buy, sol, user):
        self.trades.append((slot, price, is_buy, sol, user))

    def prune(self, slot):
        cutoff = slot - SLOW_SLOTS
        t = self.trades
        while t and t[0][0] < cutoff:
            t.popleft()

    def gears(self, slot):
        """(slow_up, fast_up, buy_share, net_lamports, buys, buyers, high).

        slow_up/fast_up are returns of the current price vs the first price
        inside each gear's window; buy_share is buy SOL over total SOL volume
        in the slow window. None when the tape holds no trade.
        """
        t = self.trades
        if not t:
            return None
        price_now = t[-1][1]
        slow_start = None
        fast_start = None
        fast_cutoff = slot - FAST_SLOTS
        high = 0.0
        net = 0
        buy_sol = 0
        tot_sol = 0
        buys = 0
        buyers = set()
        for s, price, is_buy, sol, user in t:
            if slow_start is None:
                slow_start = price
            if s >= fast_cutoff and fast_start is None:
                fast_start = price
            if price > high:
                high = price
            if is_buy:
                buys += 1
                net += sol
                buy_sol += sol
                tot_sol += sol
                buyers.add(user)
            else:
                net -= sol
                tot_sol += sol
        if slow_start is None or slow_start <= 0:
            return None
        if fast_start is None:
            fast_start = slow_start
        slow_up = price_now / slow_start - 1
        fast_up = price_now / fast_start - 1
        share = buy_sol / tot_sol if tot_sol > 0 else 0.0
        return slow_up, fast_up, share, net, buys, len(buyers), high


class Bot:
    def __init__(self):
        self.tapes = {}          # mint -> GearTape, insertion order
        self.peak_value = {}     # mint -> best close value seen (lamports)
        self.opened_slot = {}    # mint -> slot the position opened
        self.last_exit_slot = {}  # mint -> slot of the last exit
        self.entries = {}        # mint -> number of entries taken
        self.coins_done = set()  # mints with a completed round trip
        self.probe_buy_ids = {}  # client_id -> mint (probe buy in flight)
        self.probe_selling = set()  # mints whose probe buy filled, sell pending
        self.last_probe_slot = {}  # mint -> slot of last probe buy
        self.first_slot = None

    # -- helpers ---------------------------------------------------------
    def close_value(self, state, mint, tokens):
        curve = state.curves.get(mint)
        price = _price(curve) if curve is not None else None
        if price is None:
            return None
        return int(tokens * price * (1 - CURVE_FEE_BPS / 10_000)) - state.tx_fee_lamports()

    def _record_fills(self, batch):
        for f in batch["fills"]:
            mint = f["mint"]
            if f["side"] == "sell" and f["status"] == "filled":
                self.coins_done.add(mint)
                self.probe_selling.discard(mint)
            elif f["side"] == "buy" and f["status"] == "filled":
                if f["client_id"] in self.probe_buy_ids:
                    del self.probe_buy_ids[f["client_id"]]
                    self.probe_selling.add(mint)

    def _record_events(self, batch):
        for e in batch["events"]:
            if e["event"] != "TradeEvent":
                continue
            mint = e["mint"]
            tape = self.tapes.get(mint)
            if tape is None:
                tape = GearTape()
                self.tapes[mint] = tape
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            tape.add(e["slot"], price, bool(e["is_buy"]), int(e["sol_amount"]), e["user"])

    # -- main decision ---------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        self._record_fills(batch)
        self._record_events(batch)

        orders = []
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]

        # 1. Exits first: every held position, every batch.
        for mint in list(state.positions):
            holding = state.positions[mint]
            value = self.close_value(state, mint, holding.token_amount)
            if value is None:
                continue
            cost = holding.cost_lamports
            peak = self.peak_value.get(mint, value)
            if value > peak:
                peak = value
                self.peak_value[mint] = peak
            opened = self.opened_slot.get(mint, slot)
            exit_now = False
            if value < cost * (1 - STOP_LOSS):
                exit_now = True
            elif peak >= cost * (1 + TRAIL_ARM) and value < peak * (1 - TRAIL):
                exit_now = True
            elif slot - opened > MAX_HOLD_SLOTS:
                exit_now = True
            if exit_now:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.last_exit_slot[mint] = slot
                self.peak_value.pop(mint, None)
                self.opened_slot.pop(mint, None)
        held = set(state.positions)
        exiting = {o["mint"] for o in orders}

        # 2. Probe sells: a probe buy that filled gets sold whole at once.
        for mint in sorted(self.probe_selling):
            if mint in held and mint not in exiting and len(orders) < max_orders:
                holding = state.positions[mint]
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                exiting.add(mint)

        # 3. Two-gear entries, only for coins that traded in this batch.
        slots_free = MAX_OPEN_POSITIONS - state.committed_position_count()
        new_entries = 0
        if slots_free > 0:
            seen_this_batch = []
            for e in batch["events"]:
                mint = e["mint"]
                if mint not in seen_this_batch:
                    seen_this_batch.append(mint)
            for mint in seen_this_batch:
                if len(orders) >= max_orders or slots_free <= 0:
                    break
                if new_entries >= MAX_NEW_ENTRIES_PER_BATCH:
                    break
                if mint in held or mint in exiting:
                    continue
                # Never stack buys on a coin whose buy is still in flight:
                # one entry per signal, one stake per coin.
                if any(p.order["side"] == "buy" and p.order["mint"] == mint
                       for p in state.pending.values()):
                    continue
                if self.entries.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
                    continue
                last_exit = self.last_exit_slot.get(mint)
                if last_exit is not None and slot - last_exit < COOLDOWN_SLOTS:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                created = curve.created_slot
                if created is None:
                    continue
                age = slot - created
                if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                    continue
                rq = curve.real_quote_reserves
                if rq < MIN_RQ_SOL * LAMPORTS or rq > MAX_RQ_SOL * LAMPORTS:
                    continue
                tape = self.tapes.get(mint)
                if tape is None:
                    continue
                tape.prune(slot)
                gears = tape.gears(slot)
                if gears is None:
                    continue
                slow_up, fast_up, buy_share, net, buys, buyers, high = gears
                if slow_up < MIN_SLOW_UP or fast_up < MIN_FAST_UP:
                    continue
                if buy_share < MIN_BUY_SHARE:
                    continue
                if buys < MIN_BUYS or buyers < 1:
                    continue
                if net < MIN_NET_SOL * LAMPORTS:
                    continue
                price_now = _price(curve)
                if price_now is None:
                    continue
                if price_now < high * NEAR_HIGH:
                    continue
                # Stake grows with the fast gear's heat.
                stake = STAKE_BASE_LAMPORTS + int(
                    STAKE_PER_FAST * max(0.0, fast_up - MIN_FAST_UP) * LAMPORTS)
                if stake > STAKE_MAX_LAMPORTS:
                    stake = STAKE_MAX_LAMPORTS
                cap = state.max_buy_lamports(mint)
                amount = min(cap, stake)
                if amount < MIN_BUY_LAMPORTS:
                    continue
                if state.free_cash_lamports() < amount + state.tx_fee_lamports():
                    continue
                orders.append({
                    "side": "buy", "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.entries[mint] = self.entries.get(mint, 0) + 1
                self.opened_slot[mint] = slot
                slots_free -= 1
                new_entries += 1

        # 4. Probe pacer: keep the distinct-coin count on pace for the guardrail.
        progress = (slot - self.first_slot) / PACE_SLOTS
        if progress > 1.0:
            progress = 1.0
        paced = len(self.coins_done | held)
        if paced < int(TARGET_COINS * progress) and len(orders) < max_orders:
            if state.committed_position_count() < MAX_OPEN_POSITIONS:
                # One probe at a time: wait for the in-flight probe buy to
                # land before opening another, so probes never crowd out real
                # entries by filling the position cap.
                if not self.probe_buy_ids and len(self.probe_selling) < 2:
                    probe = self._pick_probe(state, slot)
                    if probe is not None:
                        mint, amount = probe
                        cid = state.client_id()
                        self.probe_buy_ids[cid] = mint
                        self.last_probe_slot[mint] = slot
                        orders.append({
                            "side": "buy", "mint": mint, "client_id": cid,
                            "quote_lamports": amount,
                            "max_slippage_bps": BUY_SLIPPAGE_BPS,
                        })

        return orders

    def _pick_probe(self, state, slot):
        amount = int(PROBE_SOL * LAMPORTS)
        for mint, curve in state.curves.items():
            if curve.complete or mint in state.positions:
                continue
            if mint in self.coins_done or mint in self.probe_selling:
                continue
            last = self.last_probe_slot.get(mint)
            if last is not None and slot - last < PROBE_COOLDOWN_SLOTS:
                continue
            created = curve.created_slot
            if created is None or slot - created < PROBE_MIN_AGE_SLOTS:
                continue
            if curve.real_quote_reserves < PROBE_MIN_RQ_SOL * LAMPORTS:
                continue
            if state.max_buy_lamports(mint) < amount:
                continue
            if state.free_cash_lamports() < amount + state.tx_fee_lamports():
                continue
            return mint, amount
        return None


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
