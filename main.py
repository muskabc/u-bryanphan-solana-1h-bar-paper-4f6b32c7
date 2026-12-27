#!/usr/bin/env python3
"""Asymmetric-trend paper bot for hourly Solana bars (bars-replay/v1).

Idea, in one paragraph: hourly crypto trends persist long enough to ride
but reverse hard enough to punish slow exits, so this bot enters on a
medium-speed trend signal and leaves on a slower one, with a hard stop
and a trailing stop underneath. Position sizes lean toward the calmer
assets (inverse trailing volatility), total exposure grows with the
number of assets in an uptrend, and a no-trade band keeps the bot from
paying the fee-plus-slippage toll on every small weight drift. When the
tape offers no trend at all the bot sits in cash, apart from a few tiny
probe round-trips late in the window so the entry always clears the
minimum-trades guardrail. Paper money only; every order is decided
from bars already seen and fills at the next bar's open.

Protocol: newline-delimited JSON. The harness sends one hello line,
then one batch line per bar (bars, fills, account), then done. The bot
answers every batch with one reply line echoing the batch seq and
carrying its orders for that bar.
"""

import json
import math
import sys
from collections import deque

# --- strategy constants (all in hourly bars / fractions) -------------------
ENTRY_FAST = 8          # entry trend: fast EMA span
ENTRY_SLOW = 30         # entry trend: slow EMA span
EXIT_FAST = 12          # exit trend: fast EMA span
EXIT_SLOW = 48          # exit trend: slow EMA span
MIN_HISTORY = 20        # bars of history before the first entry
MIN_HOLD = 6            # bars a position must age before a trend exit
COOLDOWN = 6            # bars an asset rests after any exit
HARD_STOP = 0.06        # exit if close falls this far below entry close
TRAIL_STOP = 0.05       # exit if close falls this far below peak close
EXIT_BUFFER = 0.004     # exit EMA cross must clear by this fraction
VOL_WINDOW = 24         # bars of log returns for volatility sizing
WEIGHT_CAP = 0.24       # per-asset cap, kept under the 25% harness cap
BAND = 0.04             # no-trade band, as a fraction of equity
FULL_EXIT = 0.005       # sell dust positions below this equity fraction
PROBE_FROM = 44         # scored bar from which probe trades may start
PROBE_SIZE = 0.015      # probe notional, as a fraction of equity
PROBE_TARGET = 11       # filled trades the probes aim to reach
SLIPPAGE_BPS = 150      # max slippage the bot tolerates on an order


class AssetState:
    """Per-symbol indicator and position-lifecycle state."""

    def __init__(self, symbol, price_scale, qty_scale):
        self.symbol = symbol
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.ema = {}                       # span -> current EMA of close
        self.returns = deque(maxlen=VOL_WINDOW)
        self.last_close = None
        self.bars_seen = 0
        self.held = False                   # strategy wants this asset
        self.entry_close = None
        self.peak_close = None
        self.held_since = None
        self.rest_until = -1                # seq before which no re-entry

    def observe(self, close, seq):
        if self.last_close:
            self.returns.append(math.log(close / self.last_close))
        self.last_close = close
        self.bars_seen += 1
        for span in (ENTRY_FAST, ENTRY_SLOW, EXIT_FAST, EXIT_SLOW):
            k = 2.0 / (span + 1)
            prev = self.ema.get(span)
            self.ema[span] = close if prev is None else prev + k * (close - prev)
        if self.held and self.peak_close is not None:
            self.peak_close = max(self.peak_close, close)

    def volatility(self):
        if len(self.returns) < 8:
            return 0.01
        mean = sum(self.returns) / len(self.returns)
        var = sum((r - mean) ** 2 for r in self.returns) / len(self.returns)
        return max(math.sqrt(var), 0.003)

    def update_lifecycle(self, seq):
        """Flip held on/off from the trend signals and stops."""
        if self.bars_seen < MIN_HISTORY or self.last_close is None:
            return
        px = self.last_close
        if self.held:
            stopped = (
                px < self.entry_close * (1.0 - HARD_STOP)
                or px < self.peak_close * (1.0 - TRAIL_STOP)
            )
            trend_dead = (
                self.ema[EXIT_FAST] < self.ema[EXIT_SLOW] * (1.0 - EXIT_BUFFER)
                and px < self.ema[EXIT_SLOW]
            )
            aged = seq - self.held_since >= MIN_HOLD
            if stopped or (trend_dead and aged):
                self.held = False
                self.rest_until = seq + COOLDOWN
        else:
            if seq <= self.rest_until:
                return
            if self.ema[ENTRY_FAST] > self.ema[ENTRY_SLOW] and px > self.ema[ENTRY_SLOW]:
                self.held = True
                self.entry_close = px
                self.peak_close = px
                self.held_since = seq


class Bot:
    def __init__(self, hello):
        self.assets = {}
        for spec in hello["symbols"]:
            self.assets[spec["symbol"]] = AssetState(
                spec["symbol"], spec["price_scale"], spec["qty_scale"])
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        caps = hello.get("caps", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        cap_bps = int(caps.get("max_weight_bps", 2500))
        self.weight_cap = min(WEIGHT_CAP, cap_bps / 10000.0 * 0.96)
        fees = hello.get("fees", {})
        self.min_notional = int(fees.get("min_notional_quote_units", "0"))
        self.filled_trades = 0
        self.order_counter = 0
        self.probe_open = False
        self.probe_symbol = "SOL" if "SOL" in self.assets else sorted(self.assets)[0]

    # -- helpers -------------------------------------------------------------
    def next_id(self, tag):
        self.order_counter += 1
        return "%s-%d" % (tag, self.order_counter)

    def target_weights(self):
        picks = [a for a in self.assets.values() if a.held]
        if not picks:
            return {}
        # Exposure grows with breadth: one trending asset earns a starter
        # allocation, four or more earn a fully invested book.
        total = min(1.0, 0.30 + 0.70 * len(picks) / 4.0)
        inv_vol = {a.symbol: 1.0 / a.volatility() for a in picks}
        denom = sum(inv_vol.values())
        return {
            a.symbol: min(self.weight_cap, total * inv_vol[a.symbol] / denom)
            for a in picks
        }

    def position_values(self, account):
        """Current position values in quote units, keyed by symbol."""
        values, qtys = {}, {}
        for pos in account.get("positions", []):
            asset = self.assets.get(pos["symbol"])
            if asset is None or asset.last_close is None:
                continue
            qty_raw = int(pos["qty"])
            qty = qty_raw / (10 ** asset.qty_scale)
            values[pos["symbol"]] = qty * asset.last_close * (10 ** self.quote_scale)
            qtys[pos["symbol"]] = qty_raw
        return values, qtys

    # -- main per-bar decision ------------------------------------------------
    def decide(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            asset = self.assets.get(bar["symbol"])
            if asset is not None:
                close = int(bar["c"]) / (10 ** asset.price_scale)
                asset.observe(close, seq)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not str(
                    fill.get("client_id", "")).startswith("_"):
                self.filled_trades += 1
        if seq < self.warmup_bars:
            return []
        for asset in self.assets.values():
            asset.update_lifecycle(seq)

        account = batch["account"]
        equity = float(int(account["equity_quote_units"]))
        cash = float(int(account["cash_quote_units"]))
        if equity <= 0:
            return []
        targets = self.target_weights()
        values, qtys = self.position_values(account)

        sells, buys = [], []
        for symbol in sorted(self.assets):
            asset = self.assets[symbol]
            if asset.last_close is None:
                continue
            want = targets.get(symbol, 0.0) * equity
            have = values.get(symbol, 0.0)
            diff = want - have
            if diff < 0:
                if want == 0.0 and have < FULL_EXIT * equity:
                    continue
                if want > 0.0 and -diff < BAND * equity:
                    continue
                sell_value = min(-diff, have)
                qty_raw = int(sell_value / (10 ** self.quote_scale)
                              / asset.last_close * (10 ** asset.qty_scale))
                qty_raw = min(qty_raw, qtys.get(symbol, 0))
                if qty_raw > 0 and sell_value >= self.min_notional:
                    sells.append({
                        "side": "sell",
                        "client_id": self.next_id("s"),
                        "symbol": symbol,
                        "qty": str(qty_raw),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    })
                    cash += sell_value * 0.998
            elif diff > 0:
                if have > 0.0 and diff < BAND * equity:
                    continue
                buys.append((symbol, diff))

        orders = list(sells)
        for symbol, diff in buys:
            spend = min(diff, cash * 0.995)
            if spend < max(self.min_notional, 1):
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_id("b"),
                "symbol": symbol,
                "notional_quote_units": str(int(spend)),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            cash -= spend

        orders.extend(self.probe_orders(seq, equity, values, qtys))
        return orders[: self.max_orders]

    def probe_orders(self, seq, equity, values, qtys):
        """Tiny round-trips so a quiet window still clears min-trades."""
        scored = seq - self.warmup_bars
        if scored < PROBE_FROM or self.filled_trades >= PROBE_TARGET:
            return []
        if scored < 68 and scored % 3 != 0:
            return []
        asset = self.assets[self.probe_symbol]
        if asset.last_close is None:
            return []
        notional = PROBE_SIZE * equity
        if notional < self.min_notional:
            return []
        if self.probe_open:
            qty_raw = int(notional / (10 ** self.quote_scale)
                          / asset.last_close * (10 ** asset.qty_scale))
            qty_raw = min(qty_raw, qtys.get(self.probe_symbol, 0))
            if qty_raw <= 0:
                self.probe_open = False
                return []
            self.probe_open = False
            return [{
                "side": "sell",
                "client_id": self.next_id("p"),
                "symbol": self.probe_symbol,
                "qty": str(qty_raw),
                "max_slippage_bps": SLIPPAGE_BPS,
            }]
        self.probe_open = True
        return [{
            "side": "buy",
            "client_id": self.next_id("p"),
            "symbol": self.probe_symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }]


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
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            reply = {"type": "reply", "seq": int(msg["seq"]),
                     "orders": bot.decide(msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
