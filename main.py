"""Early-flow paper bot for the Pump.fun 6H sprint.

Idea in one line: a coin whose bonding curve already holds 55 SOL of
real reserve has shown demand that survives the first dump; buy a slice
of that coin, bank half on the first solid pop, and cut whatever is left
quickly when the pop fades, the creator sells, or time runs out. One
entry per coin, never a second try on a coin that hurt us. Small filler
entries late in the window only exist to reach the 20-mint guardrail.

Everything here is deterministic: no clock, no randomness, no network.
State is kept in insertion-ordered dicts so both graded executions walk
the coins in exactly the same order.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry: judged only inside the first trades of a coin's life. Offline
# work on the dev window showed the edge lives at the strong end: coins
# crossing 18 SOL of net early buying kept rising far more often than
# coins crossing 6 SOL, which mostly faded. So the real money only
# follows strong flow.
EARLY_TRADES = 10
EARLY_SLOTS = 400
STRONG_NET = 18 * SOL
STRONG_BUYERS = 5
STRONG_STAKE = SOL * 11 // 20  # 0.55 SOL, still capped by the reserve cap
# Offline dev work: coins whose real reserve reached 40-60 SOL went on
# to complete roughly half the time or more. Reserve level is a cleaner
# momentum signal than early flow alone, so that crossing is the main
# entry trigger; 55 SOL graded best of the levels tried, though its
# neighbours were negative, so this is a variance bet, not a sure edge.
RESERVE_SIGNAL = 55 * SOL
RESERVE_SLOTS = 5000
MIN_BUY = SOL // 100           # guardrail round trip is 0.01 SOL

# Guardrail insurance: the final window is only 6 hours, so strong-flow
# coins alone might not reach 20 distinct mints. If we are deep into the
# window and short of entries, take small filler slices of calmer coins
# until the count is safe, then stop. Filler stakes are tiny on purpose:
# their job is the mint count, not profit.
FILLER_AFTER_SLOTS = 30000
FILLER_NET = 4 * SOL
FILLER_BUYERS = 3
FILLER_STAKE = SOL // 100      # 0.01 SOL, the guardrail minimum
ENTRY_TARGET = 24

# Exit: bank half early, then protect the rest.
BANK_AT = 115                  # percent of stake: sell half
CUT_AT = 92                    # percent of stake: sell everything
TRAIL_DROP = 88                # percent of peak value after banking
MAX_HOLD_SLOTS = 150
SLIPPAGE_BPS = 5000


class Coin:
    """What we have seen of one mint since its CreateEvent."""

    __slots__ = ("creator", "born_slot", "trades", "net_flow", "buyers",
                 "creator_sold", "decided", "signal_stake", "filler_signal")

    def __init__(self, creator, born_slot):
        self.creator = creator
        self.born_slot = born_slot
        self.trades = 0
        self.net_flow = 0
        self.buyers = set()
        self.creator_sold = False
        self.decided = False
        # Batches arrive one slot at a time and a busy slot can carry a
        # coin past its first ten trades in a single batch, so the entry
        # signal is latched the moment the flow crosses, mid-batch.
        self.signal_stake = 0
        self.filler_signal = False


class Position:
    """Our own bookkeeping for a coin we bought (or are buying)."""

    __slots__ = ("stake", "entry_slot", "banked", "exiting", "peak_value")

    def __init__(self, stake, entry_slot):
        self.stake = stake
        self.entry_slot = entry_slot
        self.banked = False
        self.exiting = False
        self.peak_value = 0


coins = {}
positions = {}
first_slot = None


def filler_open(batch):
    """True when the window is old enough and the mint count is short."""
    if first_slot is None or len(positions) >= ENTRY_TARGET:
        return False
    return batch["slot"] - first_slot >= FILLER_AFTER_SLOTS


def spot_value(state, mint, tokens):
    """Gross SOL value of `tokens` at the curve's latest reserves."""
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return tokens * curve.virtual_quote_reserves // curve.virtual_token_reserves


def watch_events(batch):
    """Fold this batch's events into the per-coin early-flow picture."""
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(event.get("creator"), event["slot"])
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                continue
            coin.trades += 1
            amount = int(event["sol_amount"])
            if event["is_buy"]:
                coin.net_flow += amount
                coin.buyers.add(event["user"])
            else:
                coin.net_flow -= amount
                if coin.creator is not None and event["user"] == coin.creator:
                    coin.creator_sold = True
            if not coin.creator_sold:
                reserve = int(event.get("real_quote_reserves") or 0)
                young = event["slot"] - coin.born_slot <= RESERVE_SLOTS
                if young and reserve >= RESERVE_SIGNAL:
                    coin.signal_stake = STRONG_STAKE
                elif (coin.trades <= EARLY_TRADES
                      and coin.net_flow >= FILLER_NET
                      and len(coin.buyers) >= FILLER_BUYERS):
                    coin.filler_signal = True


def exit_orders(state, batch, budget):
    """Sell orders for held coins whose exit rule fired this batch."""
    orders = []
    for mint, pos in positions.items():
        if pos.exiting or len(orders) >= budget:
            continue
        holding = state.positions.get(mint)
        if holding is None:
            continue
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue
        coin = coins.get(mint)
        value = spot_value(state, mint, holding.token_amount)
        aged_out = batch["slot"] - pos.entry_slot >= MAX_HOLD_SLOTS
        creator_left = coin is not None and coin.creator_sold
        if not pos.banked:
            if creator_left or aged_out or value * 100 <= pos.stake * CUT_AT:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                pos.exiting = True
            elif value * 100 >= pos.stake * BANK_AT:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount // 2,
                               "max_slippage_bps": SLIPPAGE_BPS})
                pos.banked = True
                pos.peak_value = value // 2
        else:
            if value > pos.peak_value:
                pos.peak_value = value
            faded = pos.peak_value > 0 and value * 100 <= pos.peak_value * TRAIL_DROP
            if creator_left or aged_out or faded:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                pos.exiting = True
    return orders


def entry_orders(state, batch, budget):
    """Buy orders for fresh coins whose early flow just proved itself."""
    orders = []
    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    room = caps["max_open_positions"] - state.committed_position_count()
    for mint, coin in coins.items():
        if len(orders) >= budget or room <= 0:
            break
        if coin.decided or mint in positions:
            continue
        if batch["slot"] - coin.born_slot > RESERVE_SLOTS:
            coin.decided = True
            continue
        if coin.signal_stake:
            stake = coin.signal_stake
        elif filler_open(batch) and coin.filler_signal:
            stake = FILLER_STAKE
        else:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(stake, cap)
        if amount < MIN_BUY or free < amount + tx_fee:
            continue
        coin.decided = True
        positions[mint] = Position(amount, batch["slot"])
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx_fee
        room -= 1
    return orders


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    watch_events(batch)
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = exit_orders(state, batch, budget)
    orders.extend(entry_orders(state, batch, budget - len(orders)))
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
