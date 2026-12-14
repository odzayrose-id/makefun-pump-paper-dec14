"""Deterministic momentum bot for make.fun's pump.fun paper replay (agent-fun/replay/v2).

Idea in one paragraph: most fresh pump.fun curves are launch bundles that get
dumped within seconds, so this bot ignores a curve until it is a few hundred
slots old. After that it watches a short rolling tape of recorded trades and
only buys when real SOL is flowing in from several distinct wallets while the
price rises moderately and sits near its window high. The first buy is small;
size is added only into continued strength, never into a falling position.
Every position leaves whole on a stop loss, a trailing stop from its best
estimated close value, a flow reversal, or a time limit. Separately, small
paced probe round trips on liquid curves keep the run above the guardrail of
a >= 0.01 SOL round trip on at least 20 distinct coins even if the momentum
side trades rarely.

Determinism: no clock, no randomness, no network, no environment reads. All
decisions come from the batch stream; iteration order is insertion order or
explicitly sorted. The grader runs this as ``python3 -P -s /bot/main.py``.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- Tunable parameters (SOL amounts are floats, converted at order time) ---
P = {
    # Entry signal, measured over the last `window` slots of recorded trades.
    "window": 40,
    "min_age_slots": 600,        # ignore fresh curves entirely
    "min_real_sol": 3.0,         # real SOL reserve bounds at entry
    "max_real_sol": 45.0,
    "min_net_sol": 4.0,          # net buy inflow over the window
    "min_buys": 6,
    "min_buyers": 12,             # distinct buying wallets
    "max_buyer_share": 0.45,     # one wallet may not dominate the inflow
    "min_price_up": 0.04,        # price vs window start
    "max_price_up": 1.20,        # already ran too far in one window: skip
    "near_high": 0.96,           # price must sit near the window high
    "min_second_half_net": 1.0,  # inflow must persist into the newer half
    # Sizing.
    "initial_sol": 0.04,
    "add_sol": 0.12,
    "stake_sol": 0.8,            # most SOL into one position, all buys summed
    "add_step": 0.015,           # add only 1.5% above the last buy's price
    "add_min_gap_slots": 8,
    "add_min_net_sol": 0.25,
    "add_min_value_ratio": 1.0,  # close value vs cost needed before adding
    "max_main_positions": 4,     # fifth slot stays free for guardrail probes
    "max_exposure_sol": 4.5,     # summed buy cost across open positions
    "cash_reserve_sol": 0.05,
    "buy_slippage_bps": 900,
    "sell_slippage_bps": 10000,  # exits always go out wide
    # Exits.
    "stop_loss": 0.15,           # close value vs cost
    "trail_arm": 0.08,           # trailing stop arms after +8%
    "trail": 0.25,               # ... and fires 25% below the peak value
    "take_profit": 0.30,          # 0 = off; else exit at this gain vs cost
    "fade_net_sol": -0.5,        # window net outflow that forces an exit
    "max_hold_slots": 300,
    "cooldown_slots": 200,
    "max_entries_per_mint": 1,
    # Guardrail probes: one >=0.01 SOL round trip paced every 10 minutes of
    # block time until 24 distinct coins are done (guardrail needs 20).
    "probe_sol": 0.012,
    "probe_target_coins": 24,
    "probe_pace_secs": 600,
    "probe_min_real_sol": 3.0,
    "probe_min_age_slots": 150,
}

CURVE_FEE_KEEP = 1.0 - 0.0125  # protocol + creator fees, roughly 1.25% a side
TAPE_KEEP_SLOTS = 160


class MintInfo:
    """Per-curve bookkeeping the shim does not keep for us."""

    __slots__ = ("created_slot", "tape", "entries", "last_exit_slot", "probe_blocked_until")

    def __init__(self):
        self.created_slot = None
        self.tape = deque()  # (slot, signed_sol, buyer_or_None, price)
        self.entries = 0
        self.last_exit_slot = -10**12
        self.probe_blocked_until = -1


class Position:
    """Our view of one open momentum position."""

    __slots__ = ("opened_slot", "peak_value", "invested", "last_add_slot", "last_add_price", "exiting")

    def __init__(self, slot, price):
        self.opened_slot = slot
        self.peak_value = 0.0
        self.invested = 0  # lamports sent in buys, filled or pending
        self.last_add_slot = slot
        self.last_add_price = price
        self.exiting = False


# --- Mutable run state, cleared by reset() on hello ---
infos = {}
positions = {}          # mint -> Position (momentum positions only)
probe_active = set()    # mints with a probe buy/sell in flight or held
bought_big = set()      # mints with a filled buy of at least 0.01 SOL
sold_any = set()        # mints with a filled sell
first_block_time = None
last_block_time = None
first_slot = None


def reset():
    infos.clear()
    positions.clear()
    probe_active.clear()
    bought_big.clear()
    sold_any.clear()
    global first_block_time, last_block_time, first_slot
    first_block_time = None
    last_block_time = None
    first_slot = None


def info_of(mint):
    info = infos.get(mint)
    if info is None:
        info = MintInfo()
        infos[mint] = info
    return info


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def close_value_sol(state, mint, tokens):
    """Estimated SOL proceeds of selling `tokens` now, fees and tx fee included."""
    curve = state.curves.get(mint)
    if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0.0
    gross = tokens * curve.virtual_quote_reserves / (curve.virtual_token_reserves + tokens)
    net = gross * CURVE_FEE_KEEP - state.tx_fee_lamports()
    return max(net, 0.0) / SOL


def window_stats(info, now_slot):
    """Flow statistics over the entry window, or None if the tape is too thin."""
    start = now_slot - P["window"]
    net = 0.0
    buy_sol = 0.0
    buys = 0
    buyers = {}
    first_price = None
    high_price = 0.0
    second_half_net = 0.0
    mid = now_slot - P["window"] // 2
    for slot, signed_sol, buyer, price in info.tape:
        if slot < start:
            continue
        if first_price is None:
            first_price = price
        if price > high_price:
            high_price = price
        net += signed_sol
        if slot >= mid:
            second_half_net += signed_sol
        if signed_sol > 0:
            buys += 1
            buy_sol += signed_sol
            if buyer is not None:
                buyers[buyer] = buyers.get(buyer, 0.0) + signed_sol
    if first_price is None or first_price <= 0 or buy_sol <= 0:
        return None
    return {
        "net": net,
        "buys": buys,
        "buyers": len(buyers),
        "top_share": (max(buyers.values()) / buy_sol) if buyers else 1.0,
        "first_price": first_price,
        "high_price": high_price,
        "second_half_net": second_half_net,
    }


def entry_signal(state, mint, now_slot):
    """Return a ranking score if the curve passes every entry filter, else None."""
    info = infos.get(mint)
    curve = state.curves.get(mint)
    if info is None or curve is None or curve.complete:
        return None
    if info.created_slot is None or now_slot - info.created_slot < P["min_age_slots"]:
        return None
    if info.entries >= P["max_entries_per_mint"]:
        return None
    if now_slot - info.last_exit_slot < P["cooldown_slots"]:
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < P["min_real_sol"] or real_sol > P["max_real_sol"]:
        return None
    stats = window_stats(info, now_slot)
    if stats is None:
        return None
    price = curve_price(curve)
    if price <= 0:
        return None
    price_up = price / stats["first_price"] - 1.0
    if not (P["min_price_up"] <= price_up <= P["max_price_up"]):
        return None
    if price < P["near_high"] * stats["high_price"]:
        return None
    if stats["net"] < P["min_net_sol"] or stats["second_half_net"] < P["min_second_half_net"]:
        return None
    if stats["buys"] < P["min_buys"] or stats["buyers"] < P["min_buyers"]:
        return None
    if stats["top_share"] > P["max_buyer_share"]:
        return None
    # Rank by inflow, with the price move capped so one vertical candle
    # cannot outrank broad, persistent buying.
    return stats["net"] * (1.0 + min(price_up, 0.5))


def ingest(state, batch):
    """Fold this batch's events and fills into our own bookkeeping."""
    global first_block_time, last_block_time, first_slot
    now_slot = batch["slot"]
    if first_slot is None:
        first_slot = now_slot
    for fill in batch["fills"]:
        mint = fill["mint"]
        if fill["status"] == "filled":
            if fill["side"] == "buy" and int(fill["quote_lamports"]) >= SOL // 100:
                bought_big.add(mint)
            if fill["side"] == "sell":
                sold_any.add(mint)
                probe_active.discard(mint)
        elif mint in probe_active and fill["side"] == "buy":
            # Probe buy refused or failed: do not retry this curve soon.
            probe_active.discard(mint)
            info_of(mint).probe_blocked_until = now_slot + 500
    traded = []
    seen_traded = set()
    for event in batch["events"]:
        mint = event["mint"]
        info = info_of(mint)
        stamp = event.get("timestamp")
        if stamp is not None:
            stamp = int(stamp)
            if first_block_time is None:
                first_block_time = stamp
            if last_block_time is None or stamp > last_block_time:
                last_block_time = stamp
        if event["event"] == "CreateEvent":
            if info.created_slot is None:
                info.created_slot = event["slot"]
        elif event["event"] == "TradeEvent":
            curve = state.curves.get(mint)
            price = curve_price(curve)
            sol_amount = int(event.get("quote_amount") or event.get("sol_amount") or 0) / SOL
            if event.get("is_buy"):
                info.tape.append((event["slot"], sol_amount, event.get("user"), price))
            else:
                info.tape.append((event["slot"], -sol_amount, None, price))
            while info.tape and info.tape[0][0] < now_slot - TAPE_KEEP_SLOTS:
                info.tape.popleft()
            if mint not in seen_traded:
                seen_traded.add(mint)
                traded.append(mint)
    return traded


def elapsed_secs(now_slot):
    if first_block_time is not None and last_block_time is not None:
        return max(0, last_block_time - first_block_time)
    if first_slot is not None:
        return max(0, int((now_slot - first_slot) * 0.4))
    return 0


def on_batch(state, batch):
    now_slot = batch["slot"]
    traded = ingest(state, batch)
    traded_set = set(traded)
    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()
    orders = []
    spend = 0  # lamports committed by orders decided in this reply

    def room_for(amount):
        free = state.free_cash_lamports() - spend
        return free - amount - tx_fee >= int(P["cash_reserve_sol"] * SOL)

    pending_buys = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}
    pending_sells = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}

    # Forget momentum positions that are gone and have nothing in flight.
    for mint in list(positions):
        if mint not in state.positions and mint not in pending_buys:
            del positions[mint]
    # Adopt any held mint we do not track and that is not a probe (defensive:
    # keeps exits working even if our bookkeeping and the account disagree).
    for mint in state.positions:
        if mint not in positions and mint not in probe_active:
            positions[mint] = Position(now_slot, curve_price(state.curves.get(mint)))

    # 1) Probe sells first: a probe exists only to complete a round trip.
    for mint in sorted(probe_active):
        holding = state.positions.get(mint)
        if holding is None or mint in pending_sells:
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        orders.append({
            "side": "sell", "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": P["sell_slippage_bps"],
        })
        pending_sells.add(mint)
        spend += tx_fee

    # 2) Momentum exits.
    for mint in list(positions):
        pos = positions[mint]
        holding = state.positions.get(mint)
        if holding is None or mint in pending_sells or pos.exiting:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue  # the replay closes completed curves itself
        value = close_value_sol(state, mint, holding.token_amount)
        if value > pos.peak_value:
            pos.peak_value = value
        cost_sol = holding.cost_lamports / SOL
        held_slots = now_slot - pos.opened_slot
        reason = None
        if P["take_profit"] > 0 and cost_sol > 0 and value >= cost_sol * (1.0 + P["take_profit"]):
            reason = "take"
        elif cost_sol > 0 and value <= cost_sol * (1.0 - P["stop_loss"]):
            reason = "stop"
        elif (
            cost_sol > 0
            and pos.peak_value >= cost_sol * (1.0 + P["trail_arm"])
            and value <= pos.peak_value * (1.0 - P["trail"])
        ):
            reason = "trail"
        elif held_slots >= P["max_hold_slots"]:
            reason = "time"
        elif held_slots >= 30 and mint in traded_set:
            stats = window_stats(info_of(mint), now_slot)
            if stats is not None and stats["net"] <= P["fade_net_sol"]:
                reason = "fade"
        if reason is None or len(orders) >= caps["max_orders_per_batch"]:
            continue
        # A pending add would reopen the position after this sell lands;
        # only a hard stop is urgent enough to sell through it.
        if mint in pending_buys and reason != "stop":
            continue
        orders.append({
            "side": "sell", "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": P["sell_slippage_bps"],
        })
        pending_sells.add(mint)
        spend += tx_fee
        pos.exiting = True
        info_of(mint).last_exit_slot = now_slot

    # Exposure across momentum positions, pending buys included.
    def exposure_lamports():
        total = 0
        for mint, pos in positions.items():
            total += pos.invested
        for pending in state.pending.values():
            if pending.order["side"] == "buy" and pending.order["mint"] not in positions:
                total += int(pending.order["quote_lamports"])
        return total

    # 3) Pyramid into strength.
    for mint in list(positions):
        pos = positions[mint]
        if pos.exiting or mint in pending_buys or mint in pending_sells:
            continue
        if mint not in state.positions or mint not in traded_set:
            continue
        if now_slot - pos.last_add_slot < P["add_min_gap_slots"]:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = curve_price(curve)
        if price <= 0 or price < pos.last_add_price * (1.0 + P["add_step"]):
            continue
        stats = window_stats(info_of(mint), now_slot)
        if stats is None or stats["net"] < P["add_min_net_sol"]:
            continue
        holding = state.positions[mint]
        value = close_value_sol(state, mint, holding.token_amount)
        if holding.cost_lamports > 0 and value < holding.cost_lamports / SOL * P["add_min_value_ratio"]:
            continue  # never average down
        stake_cap = int(P["stake_sol"] * SOL)
        amount = min(
            int(P["add_sol"] * SOL),
            stake_cap - pos.invested,
            state.max_buy_lamports(mint),
            int(P["max_exposure_sol"] * SOL) - exposure_lamports() - spend,
        )
        if amount < SOL // 50 or len(orders) >= caps["max_orders_per_batch"]:
            continue
        if not room_for(amount):
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": P["buy_slippage_bps"],
        })
        spend += amount + tx_fee
        pos.invested += amount
        pos.last_add_slot = now_slot
        pos.last_add_price = price
        pending_buys.add(mint)

    # 4) New momentum entries from curves that traded in this batch.
    completed_trips = len(bought_big & sold_any)
    main_limit = P["max_main_positions"]
    if completed_trips >= P["probe_target_coins"]:
        main_limit = caps["max_open_positions"]
    main_open = len([m for m in positions if not positions[m].exiting])
    main_open += len([m for m in pending_buys if m not in positions and m not in probe_active])
    committed = state.committed_position_count() + len(
        [o for o in orders if o["side"] == "buy" and o["mint"] not in state.positions]
    )
    candidates = []
    for mint in traded:
        if mint in positions or mint in probe_active or mint in pending_buys:
            continue
        score = entry_signal(state, mint, now_slot)
        if score is not None:
            candidates.append((-score, mint))
    candidates.sort()
    for _neg_score, mint in candidates:
        if main_open >= main_limit or committed >= caps["max_open_positions"]:
            break
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        amount = min(
            int(P["initial_sol"] * SOL),
            state.max_buy_lamports(mint),
            int(P["max_exposure_sol"] * SOL) - exposure_lamports() - spend,
        )
        if amount < SOL // 100:
            continue
        if not room_for(amount):
            break
        curve = state.curves.get(mint)
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": P["buy_slippage_bps"],
        })
        spend += amount + tx_fee
        pos = Position(now_slot, curve_price(curve))
        pos.invested = amount
        positions[mint] = pos
        info_of(mint).entries += 1
        pending_buys.add(mint)
        main_open += 1
        committed += 1

    # 5) Guardrail probe, paced by block time, one in flight at a time.
    needed = min(P["probe_target_coins"], 1 + elapsed_secs(now_slot) // P["probe_pace_secs"])
    if (
        completed_trips + len(probe_active) < needed
        and not probe_active
        and committed < caps["max_open_positions"]
        and len(orders) < caps["max_orders_per_batch"]
    ):
        amount = int(P["probe_sol"] * SOL)
        best = None
        for mint in traded:
            if mint in positions or mint in pending_buys or mint in pending_sells:
                continue
            if mint in bought_big and mint in sold_any:
                continue  # already a completed round trip; a new coin counts more
            info = infos.get(mint)
            curve = state.curves.get(mint)
            if info is None or curve is None or curve.complete:
                continue
            if info.created_slot is None or now_slot - info.created_slot < P["probe_min_age_slots"]:
                continue
            if now_slot < info.probe_blocked_until:
                continue
            real_sol = curve.real_quote_reserves / SOL
            if real_sol < P["probe_min_real_sol"]:
                continue
            if state.max_buy_lamports(mint) < amount:
                continue
            key = (-real_sol, mint)
            if best is None or key < best[0]:
                best = (key, mint)
        if best is not None and room_for(amount):
            mint = best[1]
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": P["buy_slippage_bps"],
            })
            spend += amount + tx_fee
            probe_active.add(mint)

    return orders


def on_hello(state):
    reset()


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
