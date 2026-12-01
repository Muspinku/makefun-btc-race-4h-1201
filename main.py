"""BTC scalp bot for make.fun bounty btc-race-4h-20261201-1000.

Races a long-only trading bot on 1-minute cbBTC/USDC bars (agent-fun/bars-replay/v1).
The bot reads one closed bar per batch and answers with buy/sell orders that fill
at the next bar's open, paying 4 bps fee + 2 bps modelled slippage + constant-product
price impact against the bar's pool depth.

Strategy (all integer arithmetic, fully deterministic, no clock, no network):
  * Core momentum sleeve: when the 5-bar return is at least +30 bps AND the
    60-bar return is not negative (trend filter: do not buy into a falling
    market), hold a $1,000 long position (the whole starting capital); exit it
    when the 5-bar return falls to -80 bps or worse. Entries and exits are
    sliced in $120 steps (at most one step per 2 bars), so fills are cheaper
    (smaller price impact per slice) and each round trip produces several
    filled orders. The bot waits for 61 closes before its first decision, so
    the 60-bar filter always has real data.
  * Trailing stop: if the whole position's value falls 100 bps from its peak,
    sell everything at once. The 100 bps stop is the binding exit in most
    cases; the -80 bps 5-bar exit is a backstop for fast reversals.
  * Pace sleeve: the race only counts an entry that trades at least 20 times on
    its 240-bar window, so the bot keeps a rolling count of the orders it has
    sent over the trailing 240 bars (an order reported rejected is taken back
    out of the count) and, whenever it falls behind the pace of 24 trades per
    240 bars (20 required, +4 margin for rejected orders on a volatile window,
    plus a one-trade head start), buys one extra $120 slice on the
    next small up-tick (1-bar return of at least +1 bp, or at once when it is
    4 or more trades behind) and sells it after 8 bars or a 15 bp move either
    way. The pace slice only ever runs while the bot is otherwise flat and the
    core is off, so it never disturbs the core's trailing stop; it costs about
    13 bps a round trip, so it is only ever a top-up and the core carries the
    profit.
  * Churn sleeve: while the core is on and fully invested, no pace slice can
    run and the bot would otherwise trade 0 times through a long rally and
    miss the 20-trade guardrail. So whenever it falls behind the same pace
    while invested, it sells one $120 slice and the controller rebuys it (the
    target stays $1,000) a couple of bars later. Each churn cycle costs about
    13 bps on $120, roughly $0.16, and buys two counted trades. The slice
    sold is subtracted from the trailing-stop peak at once: without that, the
    next bar would read the churn as a 1200 bps crash and liquidate the whole
    core (found and fixed during tuning on the dev window).
  * A target-position controller moves the position toward its target in $120 steps
    (at most one step per 2 bars). It only buys when the shortfall is at least a
    full $120 step, so it never sends a sub-$100 top-up that the harness would
    reject while still counting it toward the pace.
  * Buys are at least $100 (the harness minimum notional) and sells are at least
    $100 of value unless they empty the position. Every order caps slippage at
    200 bps from the latest close.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# --- strategy parameters (basis points unless noted) ---
CORE_SIZE = 1_000_000_000     # $1,000 core position, in micro-USDC (whole capital)
SLEEVE_SIZE = 120_000_000     # $120 pace slice / controller step, in micro-USDC
STEP = 120_000_000            # controller step, in micro-USDC
COOLDOWN_BARS = 2             # at most one controller trade per 2 bars
CORE_BUY_BPS = 30             # enter core when 5-bar return >= +30 bps
CORE_SELL_BPS = -80           # exit core when 5-bar return <= -80 bps
CORE_FILTER_BPS = 0           # ... and only when the 60-bar return >= 0 bps
TRAIL_BPS = 100               # trailing stop: sell all if position falls 100 bps off peak
WARMUP_CLOSES = 61            # closes needed before the first decision (60-bar filter)
MAX_SLIPPAGE_BPS = 200        # per-order slippage cap from the latest close
MIN_NOTIONAL = 100_000_000    # $100, the harness minimum notional
# --- pace sleeve (keeps the filled-trade count above the race's 20 per 240 bars) ---
PACE_WINDOW = 240             # trailing window, in bars, over which trades are counted
PACE_TARGET = 24              # filled trades wanted per pace window: 20 required,
                              # +4 margin so a few rejected orders on a volatile
                              # race window can never drop the count below the bar
PACE_HEAD_START = 1           # one extra trade of head start on the pace
PACE_DEFICIT_UNCOND = 4       # buy at once when this far behind pace, no up-tick needed
PACER_HOLD_BARS = 8           # sell a pace slice after this many bars at the latest
PACER_TP_BPS = 15             # ... or when it is up 15 bps from its entry close
PACER_SL_BPS = 15             # ... or down 15 bps
PACER_MIN_UP_BPS = 1          # buy a pace slice on a 1-bar return of at least +1 bp
CHURN_COOLDOWN = 4            # bars to wait between churn sells while invested


class Bot:
    """One run of the strategy. All state is plain ints and lists: deterministic."""

    def __init__(self):
        self.closes = []          # closes seen, ints, in bar order
        self.core_on = False
        self.peak = 0             # peak value of the held position, micro-USDC
        self.last_trade = -10 ** 9  # bars-seen counter at the last controller trade
        self.bars = 0             # batches answered
        self.pacer_on = False
        self.pacer_since = -1     # bars-seen counter at the pace slice's entry
        self.pacer_entry = 0      # close at the pace slice's entry
        self.trade_bars = []      # bars-seen counter at each order sent
        self.sent = {}            # client_id -> bars-seen counter, for sent orders
        self.churn_cool = 0       # bars left before another churn sell is allowed
        # Client ids must be unique per order across the whole run: a monotonic
        # sequence can never collide, and a fill reported against a reused id
        # would un-count the wrong trade.
        self.seq = 0

    def _emit(self, orders):
        """Stamp orders with unique client ids and count them as sent trades.

        The pace sleeve counts an order when it is sent (a fill reported
        rejected later removes it again): that keeps the count current instead
        of lagging one bar behind the fills, which matters because the pace is
        recomputed every bar.
        """
        for order in orders:
            self.seq += 1
            cid = "o%d" % self.seq
            order["client_id"] = cid
            self.sent[cid] = self.bars
            self.trade_bars.append(self.bars)
        return orders

    def position_value(self, state):
        held = state.positions.get(SYMBOL)
        if held is None or held.qty <= 0:
            return 0
        return state.value(SYMBOL, held.qty)

    def on_batch(self, state, batch):
        self.bars += 1
        # One stderr line per 240 bars, so a local replay shows the equity
        # curve and trade count as it goes.
        if self.bars % 240 == 0:
            print("bar %d: equity $%.2f, %d trades in trailing 240 bars"
                  % (self.bars, state.equity / 1_000_000, len(self.trade_bars)),
                  file=sys.stderr)
        # A fill reported rejected means the order it names never traded: take
        # it back out of the pace count (a fill is only ever reported once).
        for fill in batch.get("fills", []):
            if fill.get("status") == "rejected" and fill.get("kind") == "order":
                sent_bar = self.sent.pop(fill.get("client_id"), None)
                if sent_bar is not None and sent_bar in self.trade_bars:
                    self.trade_bars.remove(sent_bar)
        bars = [b for b in batch["bars"] if b["symbol"] == SYMBOL]
        if not bars:
            # No bar for our symbol this minute: nothing fresh to decide on.
            return []
        close = int(bars[-1]["c"])
        self.closes.append(close)
        if len(self.closes) < WARMUP_CLOSES:
            return []

        price = close
        ret5 = (price - self.closes[-6]) * 10000 // self.closes[-6]
        ret1 = (price - self.closes[-2]) * 10000 // self.closes[-2]
        ret60 = (price - self.closes[-61]) * 10000 // self.closes[-61]

        # --- core sleeve ---
        if self.core_on and ret5 <= CORE_SELL_BPS:
            self.core_on = False
            # A core exit also drops any pace slice still held, so the
            # controller empties the position at once instead of slicing out
            # over ~16 bars while the market falls (the trailing-stop branch
            # below already does the same).
            self.pacer_on = False
        if not self.core_on and ret5 >= CORE_BUY_BPS and ret60 >= CORE_FILTER_BPS:
            self.core_on = True

        # --- trailing stop on the whole position ---
        held = state.positions.get(SYMBOL)
        if held is not None and held.qty > 0:
            val = self.position_value(state)
            if val > self.peak:
                self.peak = val
            elif self.peak > 0 and (self.peak - val) * 10000 // self.peak >= TRAIL_BPS:
                self.core_on = False
                self.pacer_on = False
                self.peak = 0
                self.last_trade = self.bars
                return self._emit([{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                                    "max_slippage_bps": MAX_SLIPPAGE_BPS}])
        else:
            self.peak = 0

        # --- pace accounting: orders sent over the trailing 240 bars ---
        self.trade_bars = [b for b in self.trade_bars if self.bars - b < PACE_WINDOW]
        if self.bars >= PACE_WINDOW:
            need = PACE_TARGET + PACE_HEAD_START
        else:
            need = PACE_TARGET * self.bars // PACE_WINDOW + PACE_HEAD_START
        behind = len(self.trade_bars) < need
        deficit = need - len(self.trade_bars)

        # --- pace sleeve: stay on the 24-trades-per-240-bars pace ---
        # Only ever runs while the bot is otherwise flat and the core is off,
        # so a pace slice can never disturb the core's position or its stop.
        if self.pacer_on:
            held_bars = self.bars - self.pacer_since
            move_bps = ((price - self.pacer_entry) * 10000 // self.pacer_entry
                        if self.pacer_entry else 0)
            if (held_bars >= PACER_HOLD_BARS or move_bps >= PACER_TP_BPS
                    or move_bps <= -PACER_SL_BPS):
                self.pacer_on = False
        elif (behind and (held is None or held.qty == 0) and not self.core_on
              and (ret1 >= PACER_MIN_UP_BPS
                   or deficit >= PACE_DEFICIT_UNCOND)):
            self.pacer_on = True
            self.pacer_since = self.bars
            self.pacer_entry = price

        # --- churn sleeve: keep the pace while the core is fully invested ---
        # Sell one $120 slice when behind pace; the controller below rebuys it
        # (the target stays $1,000) after the cooldown. Shrink the trailing
        # stop's peak by the slice sold, or the next bar would read the churn
        # as a market crash and liquidate the whole core.
        if (behind and held is not None and held.qty > 0 and self.core_on
                and not self.pacer_on and self.bars - self.last_trade >= COOLDOWN_BARS
                and self.churn_cool <= 0
                and self.position_value(state) > CORE_SIZE - SLEEVE_SIZE // 2):
            churn_qty = held.qty * SLEEVE_SIZE // self.position_value(state)
            if churn_qty > 0 and state.value(SYMBOL, churn_qty) >= MIN_NOTIONAL:
                self.peak -= state.value(SYMBOL, churn_qty)
                if self.peak < 0:
                    self.peak = 0
                self.last_trade = self.bars
                self.churn_cool = CHURN_COOLDOWN
                return self._emit([{"side": "sell", "symbol": SYMBOL, "qty": churn_qty,
                                    "max_slippage_bps": MAX_SLIPPAGE_BPS}])
        if self.churn_cool > 0:
            self.churn_cool -= 1

        # --- target position and controller ---
        target = 0
        if self.core_on:
            target += CORE_SIZE
        if self.pacer_on:
            target += SLEEVE_SIZE
        if target > state.equity:
            target = state.equity
        cur = self.position_value(state)
        if self.bars - self.last_trade < COOLDOWN_BARS:
            return []
        diff = target - cur
        orders = []
        if diff >= STEP:
            amt = min(diff, state.cash, STEP)
            if amt < MIN_NOTIONAL:
                amt = min(diff, state.cash)
            if amt >= MIN_NOTIONAL:
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": amt,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif diff < 0 and held is not None and held.qty > 0:
            val = cur
            if target == 0 or -diff >= val:
                # Empty the position: exempt from the minimum-notional rule.
                orders.append({"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
            elif -diff >= MIN_NOTIONAL:
                sell_worth = min(-diff, STEP)
                qty = held.qty * sell_worth // val
                if qty > 0 and state.value(SYMBOL, qty) >= MIN_NOTIONAL:
                    orders.append({"side": "sell", "symbol": SYMBOL, "qty": qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
        if orders:
            self.last_trade = self.bars
            return self._emit(orders)
        return []


BOT = Bot()


def on_hello(state):
    global BOT
    BOT = Bot()


makefun_bars.run(BOT.on_batch, on_hello=on_hello)
