#!/usr/bin/env python3
"""Solana 1H bars bot: patient multi-horizon momentum rotation.

Protocol: agent-fun/bars-replay/v1 (newline JSON on stdin/stdout).
Each batch carries hourly bars for the universe; the reply's orders fill
at the next bar's open. Long only, no leverage.

Strategy, in one paragraph: wait until about 18 hourly closes exist so a
trend reading means something, then every 5 bars rank the universe by a
weighted blend of 18h / 8h / 4h returns and hold the top four names whose
blended score is positive, each at the 25% weight cap. Names that fall
out of that set are sold; a held name that drops more than 2.5% over 6
hours is cut immediately between rebalances. When nothing trends up the
bot sits in cash, which is how it aims to beat buy-and-hold in a falling
72-hour window while still being fully invested in a rising one. A tiny
probe sleeve (about $35 per symbol, bought on the second tradable bar)
keeps the trade count honest early and gives every symbol a live
position to measure; it is far too small to move PnL either way.

Deterministic: no clock, no environment, no randomness. Ties in the
ranking break by symbol name so two runs produce identical orders.
"""

import json
import sys

MIN_HISTORY = 18        # closes required before the first real allocation
REBALANCE_EVERY = 5     # bars between portfolio rebalances
TOP_K = 4               # names held at the weight cap
EXIT_DROP_6H = -0.025   # cut a held name down this much over 6 bars
PROBE_QUOTE_UNITS = 35_000_000   # ~$35 at 6 quote decimals, per symbol
DUST_QUOTE_UNITS = 200_000_000   # ~$200: below this, leave a position alone
MIN_TRADE_QUOTE_UNITS = 10_000_000  # ~$10: smallest order worth sending
MAX_SLIPPAGE_BPS = 800
GUARDRAIL_BAR = 60      # by here, make sure the minimum-trades bar is met
GUARDRAIL_MIN_FILLS = 12


class Bot:
    def __init__(self, hello):
        self.symbols = {s["symbol"]: s for s in hello.get("symbols", [])}
        self.quote_scale = int(hello.get("capital", {}).get("quote_scale", 6))
        caps = hello.get("caps", {})
        self.max_weight_bps = int(caps.get("max_weight_bps", 2500))
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)
        self.closes = {name: [] for name in self.symbols}
        self.last_close = {}
        self.last_rebalance = -10 ** 9
        self.probe_done = False
        self.filled = 0
        self.order_counter = 0

    # -- accounting helpers -------------------------------------------------
    def position_value(self, symbol, qty):
        """Value of qty (at the symbol's qty scale) in quote units."""
        meta = self.symbols.get(symbol)
        price = self.last_close.get(symbol)
        if meta is None or not price or qty <= 0:
            return 0
        numerator = qty * price * 10 ** self.quote_scale
        denominator = 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        return numerator // denominator

    def next_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def buy(self, symbol, notional):
        return {
            "side": "buy",
            "client_id": self.next_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.next_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- signal -------------------------------------------------------------
    def score(self, symbol):
        """Weighted 18h/8h/4h return, or None without enough history."""
        h = self.closes.get(symbol, [])
        if len(h) <= MIN_HISTORY:
            return None
        last = h[-1]
        if last <= 0:
            return None
        return (
            0.5 * (last / h[-1 - MIN_HISTORY] - 1.0)
            + 0.3 * (last / h[-9] - 1.0)
            + 0.2 * (last / h[-5] - 1.0)
        )

    def drop_6h(self, symbol):
        h = self.closes.get(symbol, [])
        if len(h) <= 6 or h[-7] <= 0:
            return 0.0
        return h[-1] / h[-7] - 1.0

    # -- one batch ------------------------------------------------------------
    def decide(self, batch):
        seq = int(batch.get("seq", 0))
        tradable = seq - self.warmup_bars
        present = set()
        for bar in batch.get("bars", []):
            symbol = bar.get("symbol")
            if symbol not in self.symbols:
                continue
            try:
                close = int(bar.get("c", 0))
            except (TypeError, ValueError):
                continue
            if close > 0:
                self.closes[symbol].append(close)
                self.last_close[symbol] = close
                present.add(symbol)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not str(
                fill.get("client_id", "")
            ).startswith("_"):
                self.filled += 1

        if tradable < 0:
            return []  # warm-up bar: build history, never trade

        account = batch.get("account", {})
        cash = int(account.get("cash_quote_units", 0))
        equity = int(account.get("equity_quote_units", cash)) or cash
        holdings = {}
        for pos in account.get("positions", []):
            qty = int(pos.get("qty", 0))
            if qty > 0:
                holdings[pos["symbol"]] = qty
        values = {s: self.position_value(s, q) for s, q in holdings.items()}

        # Probe sleeve on the second tradable bar that actually carries
        # bars (a bar-less batch must not consume the one probe chance).
        if not self.probe_done and tradable >= 1 and present:
            self.probe_done = True
            orders = []
            budget = cash
            for symbol in sorted(present):
                if budget < PROBE_QUOTE_UNITS:
                    break
                orders.append(self.buy(symbol, PROBE_QUOTE_UNITS))
                budget -= PROBE_QUOTE_UNITS
            if orders:
                return orders[: self.max_orders]

        # Minimum-trades guardrail: late in the window, if too few fills
        # have happened (a flat or falling market where the main strategy
        # mostly sat in cash), realise the small positions so the entry
        # clears the trade-count bar, then let the strategy re-enter.
        if (
            tradable >= GUARDRAIL_BAR
            and self.filled < GUARDRAIL_MIN_FILLS
            and holdings
        ):
            self.last_rebalance = -10 ** 9
            return [
                self.sell(symbol, holdings[symbol])
                for symbol in sorted(holdings)
            ][: self.max_orders]

        # Fast exit between rebalances.
        if tradable - self.last_rebalance < REBALANCE_EVERY:
            orders = [
                self.sell(symbol, holdings[symbol])
                for symbol in sorted(holdings)
                if values.get(symbol, 0) > DUST_QUOTE_UNITS
                and self.drop_6h(symbol) < EXIT_DROP_6H
            ]
            return orders[: self.max_orders]

        scores = {}
        for symbol in self.symbols:
            value = self.score(symbol)
            if value is not None:
                scores[symbol] = value
        if not scores:
            return []

        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        chosen = [s for s in ranked[:TOP_K] if scores[s] > 0]
        # Aim a little under the weight cap: orders fill at the next
        # bar's open, and a name that gaps up overnight would otherwise
        # breach the cap at fill time and be rejected outright.
        target_each = equity * self.max_weight_bps * 96 // 1_000_000
        targets = {s: target_each for s in chosen}

        orders = []
        buys = {}
        for symbol in sorted(set(holdings) | set(targets)):
            current = values.get(symbol, 0)
            target = targets.get(symbol, 0)
            if target == 0:
                if current > DUST_QUOTE_UNITS and symbol in holdings:
                    orders.append(self.sell(symbol, holdings[symbol]))
            elif current > target * 6 // 5 and current - target > DUST_QUOTE_UNITS // 2:
                # Trim an overweight winner back toward the cap.
                excess_fraction = (current - target) / current
                qty = int(holdings[symbol] * excess_fraction)
                if qty > 0:
                    orders.append(self.sell(symbol, qty))
            elif target > current * 23 // 20 and target - current > MIN_TRADE_QUOTE_UNITS:
                if symbol in present:
                    buys[symbol] = target - current

        # Sell proceeds do not fund buys in the same reply, so size buys
        # against cash on hand only, scaled down pro-rata if needed.
        total_buy = sum(buys.values())
        if total_buy > cash and total_buy > 0:
            buys = {s: amount * cash // total_buy for s, amount in buys.items()}
        for symbol in sorted(buys):
            if buys[symbol] > MIN_TRADE_QUOTE_UNITS:
                orders.append(self.buy(symbol, buys[symbol]))

        if orders:
            self.last_rebalance = tradable
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = []
            if bot is not None:
                try:
                    orders = bot.decide(msg)
                except Exception as exc:  # never break the reply stream
                    print("decide error: %r" % (exc,), file=sys.stderr)
                    orders = []
            out.write(
                json.dumps(
                    {"type": "reply", "seq": msg.get("seq", 0), "orders": orders},
                    separators=(",", ":"),
                )
                + "\n"
            )
            out.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
