"""Capitulation-breadth basket with gated washout sleeves, for the Solana 1H bar sprint.

The bot speaks agent-fun/bars-replay/v1 through the vendored shim: the harness opens with a
hello (capital, caps, fees, the symbol universe), then sends one batch per hourly bar; the
orders returned for a batch fill at the next bar's open. Everything here is deterministic:
no clock, no network, no randomness -- the same bars always produce the same orders.

Posture: cash by default. Capital only leaves cash when the tape shows a washout worth
fading, in three sleeves, widest first:

  1. Capitulation basket. When most of the universe is simultaneously deep below its
     24-bar high (breadth capitulation) and the last bar is no longer in free fall, buy a
     liquidity-weighted basket across the whole universe. Size scales with how deep the
     average drawdown is, so a mild flush deploys a probe and a true capitulation deploys
     nearly everything, always under the per-asset weight cap.
  2. Gated washout sleeve. A single asset far below its own 24-bar high (threshold scaled
     by its realized hourly volatility) whose latest bar shows stabilization -- not a new
     violent leg down, close in the upper part of the bar's range -- gets a medium sleeve.
  3. Dip-after-trend sleeve. In an established uptrend (fast EMA above slow EMA), a shallow
     pullback that has started turning up gets a smaller sleeve, so a rising final window
     is not watched entirely from cash.

Exits are symmetric across sleeves: a volatility-scaled rebound target, a trailing give-back
once a position has run, a volatility-scaled stop, and a time stop so stale sleeves return
to cash. A cooldown after each exit keeps the bot from immediately re-buying the same name.
Order sizes are also trimmed so the modelled pool impact stays modest, and every order
carries a slippage cap so a gap against the decision close refuses the fill instead of
chasing it.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Basket weights by symbol: deeper pools carry more. Unknown symbols get the default.
BASKET_WEIGHT = {
    "SOL": 0.05,
    "JITOSOL": 0.04,
    "WETH": 0.04,
    "RAY": 0.20,
    "WIF": 0.23,
    "FARTCOIN": 0.21,
    "POPCAT": 0.23,
}
DEFAULT_WEIGHT = 0.12

# Sleeve sizing, as a share of equity before severity scaling and impact trims.
WASHOUT_SHARE = 0.12
TREND_SHARE = 0.04

# Capitulation basket gates.
BASKET_MIN_BREADTH = 5          # of the universe, below its 24-bar high by BREADTH_DD
BREADTH_DD = -0.035
BASKET_MEAN_DD = -0.055         # average 24-bar drawdown needed to fire the basket
BASKET_FREEFALL = -0.018        # average last-bar return worse than this blocks entry...
BASKET_DEEP_OVERRIDE = -0.095    # ...unless the average drawdown is already this deep

# Washout / trend gates.
WASHOUT_DD_FLOOR = 0.085        # min 24-bar drawdown, scaled up by volatility below
WASHOUT_DD_VOL_MULT = 7.0
WASHOUT_MAX_LEG = -0.022        # last-bar return must be above this (stabilizing)
WASHOUT_MIN_RANGE_POS = 0.35    # close must sit at least this far up the bar's range
TREND_PULLBACK_MIN = -0.05
TREND_PULLBACK_MAX = -0.018

# Exit rules.
TARGET_VOL_MULT = 5.0
TARGET_FLOOR = 0.045
TARGET_CAP = 0.08
STOP_VOL_MULT = 6.0
STOP_FLOOR = 0.04
STOP_CAP = 0.085
TRAIL_ARM = 0.03                # trailing give-back arms once peak gain passes this
TRAIL_GIVEBACK = 0.015
TIME_STOP = {"basket": 40, "washout": 24, "trend": 18}
COOLDOWN = 10
BASKET_COOLDOWN = 8

MAX_IMPACT_BPS = 10
BUY_SLIPPAGE_BPS = 250
SELL_SLIPPAGE_BPS = 350


class Series:
    """Per-symbol bar history the strategy reads: closes, last bar, EMAs, volatility."""

    def __init__(self):
        self.closes = []
        self.last_bar = None
        self.ema_fast = None
        self.ema_slow = None

    def push(self, bar):
        close = float(bar["c"])
        self.closes.append(close)
        if len(self.closes) > 96:
            self.closes.pop(0)
        self.last_bar = bar
        if self.ema_fast is None:
            self.ema_fast = close
            self.ema_slow = close
        else:
            self.ema_fast += (close - self.ema_fast) * (2.0 / 13.0)
            self.ema_slow += (close - self.ema_slow) * (2.0 / 37.0)

    def ret(self, bars):
        if len(self.closes) <= bars:
            return None
        return self.closes[-1] / self.closes[-1 - bars] - 1.0

    def drawdown(self, bars):
        """Close versus the highest close of the last `bars` bars (<= 0)."""
        window = self.closes[-bars:]
        if len(window) < 4:
            return None
        return self.closes[-1] / max(window) - 1.0

    def hourly_vol(self, bars=24):
        window = self.closes[-(bars + 1):]
        if len(window) < 8:
            return 0.008
        rets = [window[i] / window[i - 1] - 1.0 for i in range(1, len(window))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) * (r - mean) for r in rets) / len(rets)
        return max(0.003, math.sqrt(var))

    def range_pos(self):
        bar = self.last_bar
        if bar is None:
            return 0.5
        high, low, close = float(bar["h"]), float(bar["l"]), float(bar["c"])
        if high <= low:
            return 0.5
        return (close - low) / (high - low)


class Sleeve:
    """Bookkeeping for one open position: which sleeve opened it and its peak gain."""

    def __init__(self, kind, seq, vol):
        self.kind = kind
        self.entry_seq = seq
        self.vol = vol
        self.peak_gain = 0.0


class Strategy:
    def __init__(self):
        self.series = {}
        self.sleeves = {}       # symbol -> Sleeve, for positions we opened
        self.cooldown_until = {}
        self.basket_ready_seq = 0
        self.basket_tranches = 0
        self.basket_entry_dd = None
        self.fills = 0

    # -- helpers ---------------------------------------------------------

    def series_for(self, symbol):
        found = self.series.get(symbol)
        if found is None:
            found = self.series[symbol] = Series()
        return found

    def sized(self, state, symbol, share, cash_left):
        """Quote units for a buy: share of equity, capped by weight room, cash, impact."""
        amount = int(state.equity * share)
        amount = min(amount, state.weight_room(symbol), cash_left)
        impact = state.impact_bps(symbol, amount) if amount > 0 else None
        if impact and impact > MAX_IMPACT_BPS:
            amount = amount * MAX_IMPACT_BPS // impact
        minimum = int(state.hello["fees"]["min_notional_quote_units"])
        return amount if amount >= minimum else 0

    def exit_reason(self, state, symbol, held):
        sleeve = self.sleeves.get(symbol)
        if sleeve is None:
            sleeve = self.sleeves[symbol] = Sleeve("washout", state.seq, 0.008)
        value = state.value(symbol, held.qty)
        if held.cost <= 0:
            return None
        gain = value / held.cost - 1.0
        sleeve.peak_gain = max(sleeve.peak_gain, gain)
        target = min(TARGET_CAP, max(TARGET_FLOOR, TARGET_VOL_MULT * sleeve.vol))
        stop = -min(STOP_CAP, max(STOP_FLOOR, STOP_VOL_MULT * sleeve.vol))
        age = state.seq - sleeve.entry_seq
        if gain >= target:
            return "target"
        # Rebound fade: a sleeve that has had time to work, is modestly green, and
        # whose last six bars have rolled over is sold into the fade rather than
        # ridden back to the time stop.
        ret6 = self.series_for(symbol).ret(6)
        if age >= 16 and gain >= 0.008 and ret6 is not None and ret6 <= 0.0:
            return "fade"
        if sleeve.peak_gain >= TRAIL_ARM and gain <= sleeve.peak_gain - TRAIL_GIVEBACK:
            return "trailing"
        if gain <= stop:
            return "stop"
        if age >= TIME_STOP.get(sleeve.kind, 24):
            return "time"
        return None

    # -- main callback ---------------------------------------------------

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.series_for(bar["symbol"]).push(bar)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
        if state.warming_up:
            return []

        fresh = {bar["symbol"] for bar in batch["bars"]}
        symbols = [entry["symbol"] for entry in state.hello["symbols"]]
        orders = []

        # Exits first: a sell decided on this bar fills at the next open, and its
        # proceeds never fund a buy in the same reply.
        for symbol in symbols:
            held = state.positions.get(symbol)
            if held is None or symbol not in fresh:
                continue
            if self.exit_reason(state, symbol, held):
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": held.qty,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                exited = self.sleeves.pop(symbol, None)
                self.cooldown_until[symbol] = state.seq + COOLDOWN
                if exited is not None and exited.kind == "basket":
                    # A grinding drawdown keeps the 48-bar trigger lit long after the
                    # rebound; a fresh basket needs a fresh capitulation, not the
                    # same washout re-read sideways.
                    self.basket_ready_seq = max(self.basket_ready_seq, state.seq + 24)

        selling = {order["symbol"] for order in orders}
        cash_left = state.cash
        order_cap = state.hello["caps"]["max_orders_per_bar"]

        def try_buy(symbol, share, kind, allow_add=False):
            nonlocal cash_left
            if len(orders) >= order_cap or symbol in selling:
                return False
            if symbol in state.positions and not allow_add:
                return False
            if symbol not in state.positions and state.seq < self.cooldown_until.get(symbol, 0):
                return False
            amount = self.sized(state, symbol, share, cash_left)
            if amount <= 0:
                return False
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            cash_left -= amount
            if symbol not in self.sleeves:
                self.sleeves[symbol] = Sleeve(kind, state.seq, self.series_for(symbol).hourly_vol())
            return True

        # Breadth read across the universe, on a 24-bar and a 48-bar horizon: a fast
        # capitulation shows on the first, a grinding two-day washout on the second.
        drawdowns = {}
        drawdowns48 = {}
        last_rets = {}
        for symbol in symbols:
            series = self.series_for(symbol)
            dd = series.drawdown(24)
            if dd is not None:
                drawdowns[symbol] = dd
            dd48 = series.drawdown(48)
            if dd48 is not None:
                drawdowns48[symbol] = dd48
            ret1 = series.ret(1)
            if ret1 is not None:
                last_rets[symbol] = ret1
        breadth = sum(1 for dd in drawdowns.values() if dd <= BREADTH_DD)
        breadth48 = sum(1 for dd in drawdowns48.values() if dd <= BREADTH_DD)
        mean_dd = sum(drawdowns.values()) / len(drawdowns) if drawdowns else 0.0
        mean_dd48 = sum(drawdowns48.values()) / len(drawdowns48) if drawdowns48 else 0.0
        mean_ret1 = sum(last_rets.values()) / len(last_rets) if last_rets else 0.0
        # The deeper of the two horizons drives severity and the add-on tranche.
        capitulation_dd = min(mean_dd, mean_dd48)

        # Sleeve 1: capitulation basket, in up to two tranches. The first tranche fires
        # on breadth capitulation once the tape is no longer in free fall; a second,
        # larger tranche follows if the washout deepens materially or the first strong
        # green breadth bar confirms stabilization while drawdowns are still deep.
        basket_open = any(
            sleeve.kind == "basket" and symbol in state.positions
            for symbol, sleeve in self.sleeves.items()
        )
        if not basket_open:
            self.basket_tranches = 0
            self.basket_entry_dd = None
        trigger = (
            (breadth >= BASKET_MIN_BREADTH and mean_dd <= BASKET_MEAN_DD)
            or (breadth48 >= BASKET_MIN_BREADTH and mean_dd48 <= BASKET_MEAN_DD)
        )
        if (
            self.basket_tranches == 0
            and state.seq >= self.basket_ready_seq
            and trigger
            and (mean_ret1 > BASKET_FREEFALL or capitulation_dd <= BASKET_DEEP_OVERRIDE)
        ):
            # First tranche is deliberately partial: cash stays reserved for the
            # add-on tranche nearer the washout low.
            severity = min(0.7, max(0.4, (-capitulation_dd - 0.03) / 0.035))
            fired = False
            for symbol in sorted(symbols, key=lambda s: -BASKET_WEIGHT.get(s, DEFAULT_WEIGHT)):
                if symbol in fresh:
                    weight = BASKET_WEIGHT.get(symbol, DEFAULT_WEIGHT)
                    if try_buy(symbol, weight * severity, "basket"):
                        fired = True
            if fired:
                self.basket_tranches = 1
                self.basket_entry_dd = capitulation_dd
                self.basket_ready_seq = state.seq + BASKET_COOLDOWN
        elif self.basket_tranches == 1 and basket_open:
            deepened = (
                self.basket_entry_dd is not None
                and capitulation_dd <= self.basket_entry_dd - 0.025
                and (mean_ret1 > BASKET_FREEFALL or capitulation_dd <= BASKET_DEEP_OVERRIDE)
            )
            stabilized = mean_ret1 > 0.004 and capitulation_dd <= -0.05
            if deepened or stabilized:
                fired = False
                for symbol in sorted(symbols, key=lambda s: -BASKET_WEIGHT.get(s, DEFAULT_WEIGHT)):
                    if symbol in fresh:
                        weight = BASKET_WEIGHT.get(symbol, DEFAULT_WEIGHT)
                        if try_buy(symbol, weight * 0.65, "basket", allow_add=True):
                            fired = True
                if fired:
                    self.basket_tranches = 2

        # Sleeve 2: gated washout, deepest first.
        washout_candidates = []
        for symbol in symbols if breadth >= 4 else []:
            if symbol not in fresh or symbol in state.positions:
                continue
            series = self.series_for(symbol)
            dd = drawdowns.get(symbol)
            if dd is None:
                continue
            threshold = max(WASHOUT_DD_FLOOR, WASHOUT_DD_VOL_MULT * series.hourly_vol())
            ret1 = last_rets.get(symbol, 0.0)
            if (
                dd <= -threshold
                and ret1 > WASHOUT_MAX_LEG
                and series.range_pos() >= WASHOUT_MIN_RANGE_POS
            ):
                washout_candidates.append((dd, symbol))
        for _, symbol in sorted(washout_candidates):
            try_buy(symbol, WASHOUT_SHARE, "washout")

        # Sleeve 3: dip after trend.
        for symbol in symbols:
            if symbol not in fresh or symbol in state.positions:
                continue
            series = self.series_for(symbol)
            if len(series.closes) < 36 or series.ema_fast is None:
                continue
            pullback = series.drawdown(12)
            ret1 = last_rets.get(symbol, 0.0)
            ret24 = series.ret(24)
            if (
                ret24 is not None
                and ret24 > 0.01
                and series.ema_fast > series.ema_slow
                and pullback is not None
                and TREND_PULLBACK_MIN <= pullback <= TREND_PULLBACK_MAX
                and ret1 > 0.0
            ):
                try_buy(symbol, TREND_SHARE, "trend")

        return orders


STRATEGY = Strategy()


def on_batch(state, batch):
    return STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
