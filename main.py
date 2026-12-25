#!/usr/bin/env python3
"""Tidepool Rotation: a deterministic paper-trading bot for hourly Solana bars.

Idea
----
Seven correlated assets, 72 scored hours, no shorts, 25% max weight per
symbol, roughly 15 bps of friction per side.  In that setting the edge is
not prediction at the one-hour horizon; it is (a) being invested when the
whole complex trends up, (b) mostly in cash when it trends down, and
(c) tilting what exposure remains toward the relatively strongest, least
volatile names, while trading rarely enough that fees stay small.

The bot starts with a half-weight diversified basket so it is never
fully in cash while history builds, then scores every symbol mainly on
24-hour mean reversion (hourly crypto moves overshoot and partly retrace;
the dev window shows 24h losers beating 24h winners by a wide margin),
It stays mostly invested -- beating buy-and-hold in an uptrend requires
beta -- trimming only in a hard cross-sectional selloff or deep
drawdown, and rebalances toward the best-scoring names every few bars.
Positions that break down hard are cut between rebalances.

The bot speaks agent-fun/bars-replay/v1 directly (one JSON object per
line), uses only the standard library, reads no clock, environment or
randomness, and iterates symbols in sorted order, so two runs on the same
bars produce byte-identical replies.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
BPS = 10_000

# --- strategy constants -------------------------------------------------
MIN_HISTORY = 25          # bars needed before rotation decisions
REBALANCE_EVERY = 12       # bars between scheduled rebalances
INITIAL_BASKET = ("SOL", "JITOSOL", "WETH", "RAY")  # diversified majors
INITIAL_WEIGHT = 0.125    # each; half invested while history builds
TOP_N = 4                 # most names held at once
MAX_WEIGHT = 0.24         # under the 2500 bps cap, with headroom
MIN_TRADE_FRAC = 0.04    # ignore adjustments smaller than 4% of equity
STOP_LOSS = -0.15         # cut a position down 15% from its entry close
SLIPPAGE_BPS = 250        # generous bound; depth makes impact tiny
MIN_NOTIONAL = 1_000_000  # harness minimum, quote units


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


class SymbolState:
    """Close-price history and the bot's own bookkeeping for one symbol."""

    __slots__ = ("closes", "entry_close", "qty_scale", "price_scale")

    def __init__(self, qty_scale, price_scale):
        self.closes = []
        self.entry_close = None
        self.qty_scale = qty_scale
        self.price_scale = price_scale

    def push(self, close):
        self.closes.append(close)
        if len(self.closes) > 96:
            del self.closes[:-96]

    @property
    def last(self):
        return self.closes[-1] if self.closes else None

    def momentum(self, hours):
        """Simple return over the last `hours` bars, or None if too short."""
        if len(self.closes) <= hours:
            return None
        return self.closes[-1] / self.closes[-1 - hours] - 1.0

    def hourly_vol(self, hours=24):
        c = self.closes[-(hours + 1):]
        if len(c) < 4:
            return None
        rets = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
        return max(stdev(rets), 1e-4)

    def score(self):
        """Mean-reversion score; None if unready.

        Negative 24h momentum, volatility-normalised so a quiet asset's
        dip counts as much as a wild asset's.  Shorter-horizon terms were
        tried and dropped: they mostly added score jitter, turnover and
        fees without improving the dev-window result.
        """
        if len(self.closes) < MIN_HISTORY:
            return None
        vol = self.hourly_vol()
        if vol is None:
            return None
        return -self.momentum(24) / (vol * math.sqrt(24))


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> (qty, cost_quote_units)
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.symbols = {}
        for spec in hello["symbols"]:
            self.symbols[spec["symbol"]] = SymbolState(
                int(spec["qty_scale"]), int(spec["price_scale"]))
        self.order_seq = 0
        self.orders_sent = 0
        self.last_rebalance = -10 ** 9
        self.followup = False   # sells last bar freed cash for buys
        self.peak_equity = self.equity

    # -- account ---------------------------------------------------------
    def apply_batch(self, batch):
        for bar in batch["bars"]:
            st = self.symbols.get(bar["symbol"])
            if st is not None:
                st.push(int(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.peak_equity = max(self.peak_equity, self.equity)
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        for name, st in self.symbols.items():
            if name not in self.positions:
                st.entry_close = None
            elif st.entry_close is None and st.last:
                st.entry_close = st.last

    def position_value(self, symbol):
        """Current value of a holding in quote units at its latest close."""
        held = self.positions.get(symbol)
        st = self.symbols[symbol]
        if not held or not st.last:
            return 0
        qty, _cost = held
        return qty * st.last * 10 ** self.quote_scale // 10 ** (
            st.qty_scale + st.price_scale)

    def qty_for_value(self, symbol, value):
        """Quantity (at the symbol's qty scale) worth `value` quote units."""
        st = self.symbols[symbol]
        if not st.last:
            return 0
        return value * 10 ** (st.qty_scale + st.price_scale) // (
            st.last * 10 ** self.quote_scale)

    # -- regime and targets ----------------------------------------------
    def regime_exposure(self, scores):
        """Total exposure target from the median 12h momentum.

        The seven assets move together, so the median is a decent gauge of
        whether the complex is trending.  Exposure ramps smoothly rather
        than flipping, which keeps turnover (and fees) down near zero
        momentum, and never quite reaches zero: a small stake keeps the
        bot positioned for a sharp reversal and keeps trade count up.
        """
        moms = sorted(
            m for m in (st.momentum(12) for st in self.symbols.values())
            if m is not None)
        if not moms:
            return 0.0
        median = moms[len(moms) // 2]
        # Mostly invested by default: the prize requires beating
        # buy-and-hold, which is impossible from cash in an uptrend.
        # Trim only when the whole complex is in a hard 12h selloff,
        # where dips keep deepening faster than they retrace.
        base = 0.92
        if median < -0.04:
            base = 0.70
        # Drawdown brake: halve exposure after a 10% peak-to-trough fall,
        # well inside the 25% guardrail.
        if self.peak_equity > 0:
            dd = self.equity / self.peak_equity - 1.0
            if dd < -0.10:
                base *= 0.5
        return clamp(base, 0.10, 0.95)

    def target_weights(self, scores):
        """Desired weight per symbol: top names, score- and vol-weighted."""
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        chosen = ranked[:TOP_N]
        if not chosen:
            return {}
        exposure = self.regime_exposure(scores)
        # Equal weights: score-proportional weights churn as scores jitter
        # bar to bar, and the extra turnover costs more in fees than the
        # tilt earns.  Selection carries the signal; sizing stays calm.
        weights = {name: exposure / len(chosen) for name, _s in chosen}
        # Cap each name, then hand the capped excess to the uncapped ones.
        for _ in range(len(weights)):
            excess = sum(max(w - MAX_WEIGHT, 0.0) for w in weights.values())
            if excess <= 1e-9:
                break
            room = {n: MAX_WEIGHT - w for n, w in weights.items()
                    if w < MAX_WEIGHT}
            if not room:
                break
            room_total = sum(room.values())
            for name in weights:
                if weights[name] > MAX_WEIGHT:
                    weights[name] = MAX_WEIGHT
                elif name in room:
                    weights[name] += excess * room[name] / room_total
        return {n: min(w, MAX_WEIGHT) for n, w in weights.items()}


    # -- orders ----------------------------------------------------------
    def _order(self, side, symbol, amount_key, amount):
        self.order_seq += 1
        return {
            "side": side,
            "client_id": "t%d" % self.order_seq,
            "symbol": symbol,
            amount_key: str(int(amount)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def decide(self, seq):
        if seq < self.warmup_bars:
            return []
        scores = {}
        for name in sorted(self.symbols):
            s = self.symbols[name].score()
            if s is not None:
                scores[name] = s
        if not scores:
            # No history yet: open the initial half-weight basket once,
            # so the first hours are not spent entirely in cash.
            if self.positions or self.orders_sent:
                return []
            orders = []
            for name in INITIAL_BASKET:
                if name in self.symbols and self.symbols[name].last:
                    spend = int(INITIAL_WEIGHT * self.equity)
                    if spend >= MIN_NOTIONAL and spend <= self.cash:
                        orders.append(self._order(
                            "buy", name, "notional_quote_units", spend))
                        self.symbols[name].entry_close = self.symbols[name].last
            self.orders_sent += len(orders)
            return orders[: self.max_orders]

        orders = []
        # Hard stops first, checked every bar: a position down STOP_LOSS
        # from entry is sold outright, whatever the schedule says.
        stopped = set()
        for name in sorted(self.positions):
            st = self.symbols[name]
            if st.entry_close and st.last:
                if st.last / st.entry_close - 1.0 <= STOP_LOSS:
                    qty, _ = self.positions[name]
                    if qty > 0:
                        orders.append(self._order("sell", name, "qty", qty))
                        stopped.add(name)
                        st.entry_close = None

        due = seq - self.last_rebalance >= REBALANCE_EVERY or self.followup
        self.followup = False
        # Guardrail insurance: at least 8 trades must happen.  If the
        # schedule has been too quiet by mid-window, rebalance now with a
        # finer adjustment threshold.
        quiet = seq >= 40 and self.orders_sent + len(orders) < 10
        if not due and not quiet:
            return orders[: self.max_orders]
        self.last_rebalance = seq
        threshold = MIN_TRADE_FRAC / 3.0 if quiet else MIN_TRADE_FRAC

        targets = self.target_weights(scores)
        sells, buys = [], []
        cash_after_sells = self.cash  # sells do not fund same-reply buys
        for name in sorted(set(targets) | set(self.positions)):
            if name in stopped:
                continue
            want = int(targets.get(name, 0.0) * self.equity)
            have = self.position_value(name)
            delta = want - have
            if abs(delta) < threshold * self.equity:
                continue
            if delta < 0 and have > 0:
                qty, _ = self.positions[name]
                sell_qty = qty if want == 0 else min(
                    qty, self.qty_for_value(name, -delta))
                if sell_qty > 0 and self.qty_for_value(name, MIN_NOTIONAL) <= sell_qty:
                    sells.append(self._order("sell", name, "qty", sell_qty))
            elif delta > 0:
                if delta > cash_after_sells:
                    self.followup = True  # freed sell proceeds land next bar
                spend = min(delta, cash_after_sells)
                # Leave a small cash buffer for fees on the fill.
                spend = min(spend, int(self.cash * 0.98))
                if spend >= MIN_NOTIONAL:
                    buys.append(self._order(
                        "buy", name, "notional_quote_units", spend))
                    cash_after_sells -= spend
                    if self.symbols[name].entry_close is None:
                        self.symbols[name].entry_close = self.symbols[name].last
        orders.extend(sells)
        orders.extend(buys)
        orders = orders[: self.max_orders]
        self.orders_sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise ValueError("unexpected protocol %r" % msg.get("protocol"))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise ValueError("batch before hello")
            bot.apply_batch(msg)
            orders = bot.decide(int(msg["seq"]))
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise ValueError("unknown message type %r" % kind)


if __name__ == "__main__":
    main()
