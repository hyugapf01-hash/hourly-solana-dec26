"""Hourly Solana momentum rotation bot for agent-fun/bars-replay/v1.

Protocol: the harness sends a hello line, then one batch line per hourly bar;
this bot answers every batch with exactly one orders reply (possibly empty).
Strategy, all deterministic and standard-library only:

- Cross-sectional momentum: every symbol is scored on its 3/6/12/24-bar
  returns (short horizons weighted most), divided by its recent hourly
  volatility, so a calm steady climber outranks a jumpy one.
- Trend guard: a symbol is only eligible while its fast EMA sits above its
  slow EMA and price has not fallen far below the slow EMA.
- Rotation: every 6 bars the book rotates into the top 3 eligible symbols
  with a positive score; everything else is sold. Sells fill at the next
  bar's open, so replacement buys go out on the following batch once the
  proceeds are actually in cash.
- Volatility sizing: target weights are inverse-volatility, capped per
  symbol, and total exposure scales with market breadth (how many symbols
  pass the trend guard), so a broad selloff leaves most of the book in cash.
- Risk exits checked every bar: a hard stop 6% below cost and a trailing
  stop that locks in gains once a position has been up 3%.
- The opening bar buys a small equal basket of the whole universe so the
  book is never flat while the first momentum history builds; the first
  rotation then prunes it down to the leaders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

REBALANCE_EVERY = 6        # bars between rotations
TOP_N = 3                  # fresh picks per rotation (a 4th held name may stay)
KEEP_RANK = 5              # hysteresis: keep a held symbol still ranked this high
MAX_SLIPPAGE_BPS = 300     # bound on slippage + impact vs the latest close
HARD_STOP = 0.93           # sell when value falls to 93% of cost
TRAIL_ARM = 1.03           # trailing stop arms once up 3% on cost
TRAIL_GIVEBACK = 0.94      # ... and exits 6% below the peak value ratio
COOLDOWN_BARS = 6          # no rebuy of a stopped-out symbol for this long
BASKET_WEIGHT = 0.12       # opening basket weight per symbol
MAX_TARGET_WEIGHT = 0.245  # per-symbol target cap (harness cap is 25%)
MIN_TRADE_FRAC = 0.03      # ignore top-ups smaller than 3% of equity

# Per-symbol close history (floats; only ratios are used), EMA pair, last bar time.
closes = {}
ema_fast = {}
ema_slow = {}
last_t = {}
# Peak value/cost ratio seen per held symbol, and stop-out cooldown expiry seq.
peak_ratio = {}
cooldown_until = {}
# True when sells went out last batch and buys should follow this batch.
pending_buys = False
# True once the opening basket (or first rotation) has been sent.
started = False


def record_bars(state, batch):
    """Append each symbol's new bar close once, updating its EMAs."""
    for bar in batch["bars"]:
        sym = bar["symbol"]
        if last_t.get(sym) == bar["t"]:
            continue
        last_t[sym] = bar["t"]
        price = float(int(bar["c"]))
        closes.setdefault(sym, []).append(price)
        if sym not in ema_fast:
            ema_fast[sym] = price
            ema_slow[sym] = price
        else:
            ema_fast[sym] += (price - ema_fast[sym]) * (2.0 / 7.0)    # 6-bar EMA
            ema_slow[sym] += (price - ema_slow[sym]) * (2.0 / 19.0)   # 18-bar EMA


def hourly_vol(sym):
    """Stdev of the last 24 hourly log returns, floored so calm symbols
    do not get absurd scores or weights."""
    hist = closes.get(sym, [])
    rets = [math.log(hist[i] / hist[i - 1]) for i in range(max(1, len(hist) - 24), len(hist))]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


def momentum_score(sym):
    """Volatility-normalised blend of trailing returns; None without history."""
    hist = closes.get(sym, [])
    if len(hist) < 4:
        return None
    blend = 0.0
    weight = 0.0
    for lookback, w in ((3, 0.35), (6, 0.30), (12, 0.20), (24, 0.15)):
        if len(hist) > lookback:
            blend += w * (hist[-1] / hist[-1 - lookback] - 1.0)
            weight += w
    if weight == 0.0:
        return None
    return (blend / weight) / (hourly_vol(sym) * math.sqrt(6.0))


def trend_ok(sym):
    """Trend guard: fast EMA above slow EMA, price not far under the slow EMA."""
    hist = closes.get(sym, [])
    if not hist or sym not in ema_fast:
        return False
    return ema_fast[sym] >= ema_slow[sym] * 0.998 and hist[-1] >= ema_slow[sym] * 0.99


def ranked_targets(state):
    """Eligible symbols best-first, plus how many pass the trend guard."""
    scored = []
    breadth = 0
    for entry in state.hello["symbols"]:
        sym = entry["symbol"]
        if state.seq < cooldown_until.get(sym, -1):
            continue
        if trend_ok(sym):
            breadth += 1
            score = momentum_score(sym)
            if score is not None and score > 0:
                scored.append((score, sym))
    scored.sort(key=lambda item: (-item[0], item[1]))
    ranked = [sym for _, sym in scored]
    targets = ranked[:TOP_N]
    # Hysteresis: a held symbol still near the top stays instead of being
    # sold and possibly rebought next rotation, which only pays fees twice.
    # Keeping a fourth name also lifts the exposure ceiling (4 x ~24.5%)
    # toward fully invested in a broad rally, where buy-and-hold is hardest
    # to beat from a 75%-invested book.
    for sym in ranked[TOP_N:KEEP_RANK]:
        if sym in state.positions and len(targets) < TOP_N + 1:
            targets.append(sym)
    return targets, breadth


def sell_orders(state, symbols):
    orders = []
    for sym in symbols:
        holding = state.positions.get(sym)
        if holding is not None and holding.qty > 0:
            orders.append({
                "side": "sell",
                "symbol": sym,
                "qty": holding.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            peak_ratio.pop(sym, None)
    return orders


def risk_exits(state):
    """Symbols hitting the hard or trailing stop on this bar."""
    exits = []
    for sym, holding in sorted(state.positions.items()):
        if holding.cost <= 0:
            continue
        ratio = state.value(sym, holding.qty) / holding.cost
        peak_ratio[sym] = max(peak_ratio.get(sym, ratio), ratio)
        if ratio <= HARD_STOP:
            exits.append(sym)
        elif peak_ratio[sym] >= TRAIL_ARM and ratio <= peak_ratio[sym] * TRAIL_GIVEBACK:
            exits.append(sym)
    return exits


def buy_orders(state, targets, breadth):
    """Top the target symbols up to inverse-volatility weights.

    Total exposure is 90% of equity scaled by breadth: full size only when
    at least half the universe is in an uptrend, half size in a weak tape.
    """
    if not targets or state.cash <= 0 or state.equity <= 0:
        return []
    universe = len(state.hello["symbols"])
    exposure = 0.98 if breadth * 2 >= universe else 0.55
    inv_vol = {sym: 1.0 / hourly_vol(sym) for sym in targets}
    total_inv = sum(inv_vol.values())
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    wanted = []
    for sym in targets:
        weight = min(MAX_TARGET_WEIGHT, exposure * inv_vol[sym] / total_inv)
        desired = int(state.equity * weight)
        held = state.positions.get(sym)
        current = state.value(sym, held.qty) if held else 0
        delta = min(desired - current, state.weight_room(sym))
        if delta >= max(min_notional, int(state.equity * MIN_TRADE_FRAC)):
            wanted.append((sym, delta))
    total = sum(amount for _, amount in wanted)
    if total <= 0:
        return []
    # Never spend cash we do not have: scale every buy down proportionally.
    cash_budget = int(state.cash * 0.995)
    orders = []
    for sym, amount in wanted:
        if total > cash_budget:
            amount = amount * cash_budget // total
        if amount >= min_notional:
            orders.append({
                "side": "buy",
                "symbol": sym,
                "notional_quote_units": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
    return orders


def opening_basket(state):
    """Equal small buys across the universe on the first tradable bar."""
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    orders = []
    for entry in state.hello["symbols"]:
        sym = entry["symbol"]
        amount = min(int(state.equity * BASKET_WEIGHT), state.weight_room(sym))
        if amount >= min_notional and state.close(sym) is not None:
            orders.append({
                "side": "buy",
                "symbol": sym,
                "notional_quote_units": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
    return orders


def on_batch(state, batch):
    global pending_buys, started
    record_bars(state, batch)
    if state.warming_up:
        return []

    # Risk exits run every bar, ahead of any scheduled rotation.
    exits = risk_exits(state)
    if exits:
        for sym in exits:
            cooldown_until[sym] = state.seq + COOLDOWN_BARS
        pending_buys = True
        return sell_orders(state, exits)

    if not started:
        started = True
        if state.seq < REBALANCE_EVERY:
            return opening_basket(state)
        pending_buys = True  # warm-up gave us history: rotate straight away

    if pending_buys:
        pending_buys = False
        targets, breadth = ranked_targets(state)
        # A target list can shrink after stops; drop anything no longer wanted.
        stale = [sym for sym in sorted(state.positions) if sym not in targets]
        if stale:
            pending_buys = True
            return sell_orders(state, stale)
        return buy_orders(state, targets, breadth)

    if state.seq % REBALANCE_EVERY == 0 and state.seq > 0:
        targets, breadth = ranked_targets(state)
        stale = [sym for sym in sorted(state.positions) if sym not in targets]
        if stale:
            pending_buys = True
            return sell_orders(state, stale)
        return buy_orders(state, targets, breadth)

    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
