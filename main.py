"""Volatility-adaptive 90-bar momentum bot for cbBTC (agent-fun/bars-replay/v1).

Strategy, chosen by a tuning/confirmation split over three frozen 24-hour
cbBTC windows (see BUILD-REPORT.md):

  * At 1-minute scale cbBTC is a near random walk (1-min return stdev
    ~7 bps, lag-1 autocorr ~+0.05 to +0.12, 8-24% of bars flat) while a
    full round trip costs ~15 bps at $100 size (fee 4 bps + slippage 2 bps
    + constant-product impact against ~$600-700k pool depth). Directional
    trading on 1-minute signals is negative-expectancy after fees, and
    every mean-reversion variant tested lost money on every window
    (-$14 to -$20 per 24h window).
  * At the 90-bar horizon there is trend structure on trending days: the
    bot buys only when the 90-bar log return clears a volatility-adaptive
    bar, max(55 bps, 1.0x the rolling stdev of 90-bar returns over the
    last 240 bars), and exits to cash on the symmetric reversal (return
    below minus the same bar). The 55 bps floor keeps the bot in cash
    through quiet regimes, which bounds whipsaw losses.
  * Position changes are paced at $100 per bar (at most one order per
    batch), the harness minimum size: each trade pays the least price
    impact the pool charges instead of ~16 bps one-way for a full $1,000
    order, and the pool resets every bar, so pacing is nearly free. A
    stop-loss was tested and REJECTED: it made the losing regime worse
    (-$14 vs -$7 on the worst half) by cutting pullbacks and re-entering.
    The bot is long-only, never uses leverage, and holds at most one
    position.
  * Revision (2 Dec): a whipsaw brake. The losing half of the dev window
    is where the 90-bar signal chops: three target flips inside 240 bars
    tightens the entry bar by half again, and two losing round trips in a
    row sit the bot out for 60 bars (a breakout twice the bar overrides
    the sit-out). On the dev window it changes nothing (official grade
    still +$27.07); on the 4h-kit window it cuts the choppy half from
    -$13.11 to -$3.38 and lifts that window from +$19.39 to +$29.46 in
    the real-bot replay. Exits always use the plain bar.
  * Measured on the official dev window with the kit's grade-local (see
    BUILD-REPORT.md for the full tuning/confirmation/sensitivity tables).

Deterministic: every decision is a pure function of the closes and the
account the harness reports. No clock, no environment, no randomness,
no files, no network. Standard library only.

Protocol: newline-delimited JSON on stdin/stdout, one reply per batch
echoing its seq. The wire code lives in vendor/makefun_bars.py, a
byte-for-byte copy of the kit's Python SDK shim.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

LOOKBACK_BARS = 90        # momentum window, in bars (minutes)
SIG_LOOKBACK = 240        # rolling window (bars) for the stdev of 90-bar returns
SIG_FALLBACK_BPS = 52.0   # stdev of 90-bar returns before enough history exists
THR_FLOOR_BPS = 55.0      # minimum entry/exit threshold, in bps
STEP_QUOTE_UNITS = 100_000_000   # $100.00 of notional per bar, in micro-USDC
MIN_NOTIONAL_UNITS = 100_000_000  # $100.00, the harness minimum per buy
MAX_SLIPPAGE_BPS = 100    # dev max close->next-open gap is ~26 bps; 100 never binds


def _pstdev(values):
    """Population stdev, computed with fsum so it is bit-deterministic."""
    n = len(values)
    mean = math.fsum(values) / n
    return math.sqrt(math.fsum((v - mean) * (v - mean) for v in values) / n)


class MomentumBot:
    def __init__(self, hello):
        sym = hello["symbols"][0]
        self.qty_scale = int(sym["qty_scale"])
        self.price_scale = int(sym["price_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = []        # latest close per batch, in raw price units
        self.r90_history = []   # 90-bar log return (bps) per batch, once defined
        # --- Whipsaw brake (added in revision; see _brake_notes in on_batch) ---
        # The dev window's losing half bleeds exactly when the 90-bar signal
        # flips back and forth: the bot pays ~15 bps a round trip to buy
        # high and sell low, over and over. These fields watch for that
        # regime from the bot's own decisions only (closes + targets, no
        # clock, no outside data), so the brake is deterministic.
        self.flip_bars = []     # bar indices where the raw signal target flipped
        self.last_target = None  # last non-hold signal target: 1.0 long, 0.0 cash
        self.cool_until = -1     # no new buys before this bar index (brake)
        self.loss_streak = 0     # consecutive completed round trips that lost money
        self.trip_buys = []      # closes at which the open trip bought (paced $100/bar)
        self.trip_sells = []     # closes at which the open trip sold (paced $100/bar)

    def _trip_result_bps(self):
        """Approx net result of the open round trip, in bps.

        Compares the average close the trip bought at with the average
        close it sold at, minus ~30 bps for the two one-way costs the
        harness charges (fee 4 + slippage 2 + impact ~9 bps each way at
        $100 steps). Only a sign is ever used: positive means the trip
        made money, negative means the whipsaw ate it.
        """
        if not self.trip_buys or not self.trip_sells:
            return None
        entry = math.fsum(self.trip_buys) / len(self.trip_buys)
        exit_ = math.fsum(self.trip_sells) / len(self.trip_sells)
        if entry <= 0 or exit_ <= 0:
            return None
        return (math.log(exit_ / entry) * 10000.0) - 30.0

    def _recent_flips(self, n):
        """Signal-target flips in the last 240 bars (a 4-hour lookback)."""
        while self.flip_bars and self.flip_bars[0] <= n - 240:
            self.flip_bars.pop(0)
        return len(self.flip_bars)

    def _qty_for_value(self, value_units, price):
        """Quantity (qty_scale units) worth value_units at price."""
        return (
            value_units * 10 ** (self.qty_scale + self.price_scale)
            // (price * 10 ** self.quote_scale)
        )

    def on_batch(self, state, batch):
        close = state.close(SYMBOL)
        # Defensive input check (added in revision): a missing, zero or
        # negative close can never produce a sane log return, and a
        # non-finite one would poison every later decision. Skip the bar
        # instead of trading on garbage; the history stays untouched.
        if close is None or close <= 0:
            return []
        self.closes.append(close)
        n = len(self.closes)
        if n > LOOKBACK_BARS:
            r90 = math.log(self.closes[-1] / self.closes[-1 - LOOKBACK_BARS]) * 10000.0
            self.r90_history.append(r90)
        else:
            return []
        if state.warming_up:
            return []
        r90 = self.r90_history[-1]
        recent = self.r90_history[-SIG_LOOKBACK:]
        sigma = _pstdev(recent) if len(recent) > 30 else SIG_FALLBACK_BPS
        threshold = max(THR_FLOOR_BPS, sigma)

        holding = state.positions.get(SYMBOL)
        held_qty = holding.qty if holding is not None else 0
        pos_value = state.value(SYMBOL, held_qty, close)
        weight = pos_value / state.equity if state.equity > 0 else 0.0

        # Raw signal target from the plain bar: 1.0 = long, 0.0 = cash.
        # (The plain bar, not the tightened one, is what the flip counter
        # watches: the brake measures the signal's own chopping.)
        if r90 > threshold:
            raw_target = 1.0
        elif r90 < -threshold:
            raw_target = 0.0
        else:
            return []
        if self.last_target is not None and raw_target != self.last_target:
            self.flip_bars.append(n)
        self.last_target = raw_target
        # Whipsaw regime: three signal flips inside 240 bars means the
        # 90-bar return is chopping across the bar instead of trending
        # through it. Entries then demand a bar half as high again, so the
        # bot stops paying ~15 bps for every wiggle. Exits always use the
        # plain bar: a losing position is never held hostage by the brake.
        whipsaw = self._recent_flips(n) >= 3
        entry_bar = threshold * 1.5 if whipsaw else threshold
        if raw_target > 0.0 and r90 <= entry_bar:
            return []
        target = raw_target
        if target > weight + 0.05:
            # Loss-streak brake: after two losing round trips in a row the
            # bot sits out 60 bars instead of re-buying the next wiggle.
            # A genuinely strong breakout (twice the plain bar) overrides
            # the sit-out, so a real trend start is never missed.
            if n < self.cool_until and r90 <= 2.0 * threshold:
                return []
            if state.cash < self.min_notional:
                return []
            self.trip_buys.append(close)
            spend = min(STEP_QUOTE_UNITS, state.cash)
            return [{
                "side": "buy",
                "symbol": SYMBOL,
                "notional_quote_units": spend,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        if target < weight - 0.05 and held_qty > 0:
            sell_value = min(STEP_QUOTE_UNITS, pos_value)
            emptying = pos_value - sell_value < self.min_notional
            if emptying:
                # Empty the position: send the exact held quantity, never a
                # rounded conversion of its value, so no dust is left behind
                # (a truncated qty_for_value would leave a sub-cent remainder
                # that no later sell could clear).
                qty = held_qty
            else:
                qty = self._qty_for_value(sell_value, close)
            if qty <= 0:
                return []
            self.trip_sells.append(close)
            if emptying:
                # The trip closes on this bar: score it, and if it lost
                # money twice running, arm the 60-bar brake.
                result = self._trip_result_bps()
                if result is not None:
                    self.loss_streak = self.loss_streak + 1 if result < 0 else 0
                    if self.loss_streak >= 2:
                        self.cool_until = n + 60
                self.trip_buys = []
                self.trip_sells = []
            return [{
                "side": "sell",
                "symbol": SYMBOL,
                "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        return []


def main():
    bot = None

    def on_hello(state):
        nonlocal bot
        bot = MomentumBot(state.hello)

    def on_batch(state, batch):
        return bot.on_batch(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
