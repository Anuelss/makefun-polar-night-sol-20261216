"""Polar Night SOL Hourly Sprint bot (agent-fun/bars-replay/v1).

Pure Python stdlib, single file, deterministic: no clock, no environment,
no randomness. Orders decided on a bar fill at the next bar's open, so the
strategy is deliberately slow: it re-evaluates targets hourly but only
trades through wide hysteresis bands, because every round trip pays the
fee plus modelled slippage (about 30 bps here) before price impact.

Idea, in one paragraph: rank the seven hourly symbols by a blend of
6/12/24-bar momentum, penalised by recent hourly volatility; let market
breadth (share of symbols above their slow EMA) and the median 12-bar
return set total exposure, from a small probe position in a falling
market up to near-full investment in a broad uptrend; hold at most four
names, never both SOL and JITOSOL (the same underlying), at most two
memecoins; exit on trend break, a hard stop, or a trailing drawdown
from the position's peak close. Staying mostly in cash when the tape
falls is what beats buy-and-hold there; concentrating in the strongest
names at up to the 25% weight cap is what beats it when the tape rises.
"""

import json
import math
import sys

FAST = 6            # fast EMA span (bars)
SLOW = 18           # slow EMA span (bars)
MAX_NAMES = 4       # most positions held at once
WEIGHT_CAP = 0.24   # per-name cap, just under the 25% harness cap
CASH_RESERVE = 0.03
BUY_BAND = 0.06     # buy only if target exceeds current weight by this
TRIM_BAND = 0.10    # trim only if current weight exceeds target by this
DECISION_EVERY = 6  # target changes only on these bars; exits any bar
COOLDOWN = 12       # bars before adding to a name traded recently
MIN_WEIGHT = 0.05    # smallest target worth a position
STOP_LOSS = -0.035  # exit a position down this much from cost
TRAIL_DRAWDOWN = 0.06
BUY_SLIPPAGE_BPS = 250
SELL_SLIPPAGE_BPS = 500
CLUSTERS = (("SOL", "JITOSOL"), ("FARTCOIN", "POPCAT", "WIF"))
CLUSTER_LIMITS = (1, 2)


def ema(values, span):
    """Exponential moving average of the tail of values, seeded at its head."""
    if not values:
        return None
    window = values[-span * 3:]
    k = 2.0 / (span + 1.0)
    out = window[0]
    for v in window[1:]:
        out += k * (v - out)
    return out


def ret(closes, bars):
    """Return over the last `bars` closes (shorter history: since the start)."""
    if len(closes) < 2:
        return 0.0
    back = min(bars, len(closes) - 1)
    start = closes[-1 - back]
    if start <= 0:
        return 0.0
    return closes[-1] / start - 1.0


def hourly_vol(closes, bars=18):
    """Stdev of hourly log returns over the recent window."""
    tail = closes[-(bars + 1):]
    if len(tail) < 4:
        return 0.01
    rets = [math.log(b / a) for a, b in zip(tail, tail[1:]) if a > 0 and b > 0]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def median(values):
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}
        self.peaks = {}          # symbol -> highest close since position seen
        self.last_trade_bar = {}  # symbol -> seq of our last order in it
        self.filled = 0
        self.order_seq = 0
        self.first_tradable = None
        self.peak_equity = 0

    # -- account helpers -------------------------------------------------
    def position_value(self, symbol, qty, price_raw):
        meta = self.meta[symbol]
        scale = 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        return qty * price_raw * (10 ** self.quote_scale) // scale

    # -- signal ----------------------------------------------------------
    def signals(self):
        """Per-symbol dict: score, returns, EMAs, volatility. Sorted best first."""
        rows = []
        for symbol in self.symbols:
            closes = self.closes[symbol]
            if len(closes) < 3:
                continue
            r6, r12, r24 = ret(closes, 6), ret(closes, 12), ret(closes, 24)
            vol = hourly_vol(closes)
            # Momentum blend; the volatility term keeps a wild name from
            # outranking a steady one on the same raw return.
            score = 2.0 * r6 + 1.3 * r12 + 0.7 * r24 - 1.5 * vol
            rows.append({
                "symbol": symbol,
                "close": closes[-1],
                "ema_fast": ema(closes, FAST),
                "ema_slow": ema(closes, SLOW),
                "r6": r6, "r12": r12, "r24": r24,
                "vol": vol, "score": score,
            })
        rows.sort(key=lambda r: (-r["score"], r["symbol"]))
        return rows

    def exposure(self, rows):
        """Total target weight from breadth and the median 12-bar return."""
        if not rows:
            return 0.0
        breadth = sum(1 for r in rows if r["close"] > r["ema_slow"]) / len(rows)
        med12 = median([r["r12"] for r in rows])
        if breadth >= 0.70 and med12 > 0.010:
            return 0.92
        if breadth >= 0.55 and med12 > 0.0:
            return 0.55
        if breadth >= 0.42 and med12 > -0.005:
            return 0.25
        return 0.06  # falling tape: a small probe in the strongest name only

    def targets(self, rows, held):
        """Target weight per symbol (only names worth holding)."""
        exposure = self.exposure(rows)
        if exposure <= 0:
            return {}
        probe_only = exposure <= 0.07
        picked = []
        cluster_counts = [0, 0]
        for row in rows:
            if len(picked) >= (1 if probe_only else MAX_NAMES):
                break
            symbol = row["symbol"]
            strong = (
                row["score"] > 0.020
                and row["close"] > row["ema_slow"]
                and row["r12"] > 0.0
                and row["r6"] > -0.008
            )
            # Hysteresis: a held name stays while it is merely mediocre,
            # so ranking noise alone never forces a paid round trip.
            keep = (symbol in held and not probe_only
                    and row["score"] > -0.006 and row["r6"] > -0.02)
            # Even the falling-tape probe needs a genuinely rising name;
            # otherwise cash is the position.
            probe = probe_only and row["score"] > 0.005 and row["r6"] > 0.0
            if not (strong or keep or probe):
                continue
            blocked = False
            for idx, cluster in enumerate(CLUSTERS):
                if symbol in cluster and cluster_counts[idx] >= CLUSTER_LIMITS[idx]:
                    blocked = True
            if blocked:
                continue
            for idx, cluster in enumerate(CLUSTERS):
                if symbol in cluster:
                    cluster_counts[idx] += 1
            picked.append(row)
        if not picked:
            return {}
        raw = {r["symbol"]: max(r["score"], 0.004) / (1.0 + 25.0 * r["vol"])
               for r in picked}
        total = sum(raw.values())
        weights = {}
        for symbol, value in raw.items():
            weight = min(WEIGHT_CAP, exposure * value / total)
            if weight >= MIN_WEIGHT or probe_only:
                weights[symbol] = weight
        # Redistribute what the cap and the minimum left unspent, once,
        # to names still under the cap.
        spare = exposure - sum(weights.values())
        if spare > 0.02:
            room = {s: WEIGHT_CAP - w for s, w in weights.items() if w < WEIGHT_CAP}
            room_total = sum(room.values())
            if room_total > 0:
                for symbol, cap_room in room.items():
                    weights[symbol] += min(cap_room, spare * cap_room / room_total)
        return weights

    # -- one batch -------------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.meta:
                price = int(bar["c"]) / (10 ** int(self.meta[symbol]["price_scale"]))
                if price > 0:
                    self.closes[symbol].append(price)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
        if seq < self.warmup:
            return []
        if self.first_tradable is None:
            self.first_tradable = seq
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= 0:
            return []
        positions = {}
        for pos in account["positions"]:
            qty = int(pos["qty"])
            if qty > 0:
                positions[pos["symbol"]] = (qty, int(pos["cost_quote_units"]))
        for symbol in list(self.peaks):
            if symbol not in positions:
                del self.peaks[symbol]
        for symbol in positions:
            if self.closes.get(symbol):
                peak = max(self.peaks.get(symbol, 0.0), self.closes[symbol][-1])
                self.peaks[symbol] = peak

        rows = self.signals()
        if not rows:
            return []
        by_symbol = {r["symbol"]: r for r in rows}
        target = self.targets(rows, set(positions))
        # Portfolio-level brake: the guardrail allows 25% drawdown, but a
        # bot already down 10% from its peak has read the tape wrong, so
        # halve every target until equity recovers toward the peak.
        self.peak_equity = max(self.peak_equity, equity)
        if self.peak_equity > 0 and equity / self.peak_equity - 1.0 < -0.10:
            target = {s: w * 0.5 for s, w in target.items() if w * 0.5 >= MIN_WEIGHT}

        # Opening probe: two bars in there is barely a signal, but sitting
        # in cash through the first day forfeits the uptrend case. Buy the
        # three strongest names small; the rules below manage them after.
        if seq - self.first_tradable == 2 and not positions and self.filled == 0:
            target = {r["symbol"]: 0.05 for r in rows[:3]}

        # Guardrail insurance: at least 8 trades. If the tape gave no
        # signal for a day, toggle a small probe in the strongest name.
        if seq - self.first_tradable >= 24 and self.filled < 8 and seq % 6 == 0:
            best = rows[0]["symbol"]
            if best not in positions:
                target.setdefault(best, 0.05)

        # Target changes happen on decision bars only. Between them the
        # only orders allowed are protective exits, so hourly ranking
        # noise cannot churn the book and bleed fees.
        age = seq - self.first_tradable
        decision = age % DECISION_EVERY == 0 or age == 2
        orders = []
        sells_value = 0
        # Exits and trims first; their proceeds cannot fund same-bar buys,
        # so buys below are sized against cash actually on hand.
        for symbol in sorted(positions):
            qty, cost = positions[symbol]
            row = by_symbol.get(symbol)
            closes = self.closes.get(symbol, [])
            if not closes:
                continue
            price_raw = int(round(closes[-1] * (10 ** int(self.meta[symbol]["price_scale"]))))
            value = self.position_value(symbol, qty, price_raw)
            weight = value / equity
            gain = (value / cost - 1.0) if cost > 0 else 0.0
            peak = self.peaks.get(symbol, closes[-1])
            trailing = peak > 0 and closes[-1] / peak - 1.0 < -TRAIL_DRAWDOWN
            trend_break = row is not None and (
                closes[-1] < 0.99 * row["ema_slow"] and row["r6"] < -0.008
            )
            want = target.get(symbol, 0.0)
            exit_all = (
                (decision and want <= 0.0
                 and (trend_break or (row and row["score"] < -0.01)))
                or (gain < STOP_LOSS and row is not None and row["r6"] < 0)
                or (trailing and row is not None and closes[-1] < row["ema_fast"])
            )
            sell_qty = 0
            if exit_all:
                sell_qty = qty
            elif decision and weight - want > TRIM_BAND and want > 0:
                sell_qty = int(qty * (weight - want) / weight)
            if sell_qty > 0:
                orders.append(self._order("sell", symbol, sell_qty))
                sells_value += value * sell_qty // qty
                self.last_trade_bar[symbol] = seq

        spendable = max(0, cash - int(equity * CASH_RESERVE))
        for symbol in sorted(target, key=lambda s: -target[s]) if decision else []:
            if len(orders) >= self.max_orders:
                break
            row = by_symbol.get(symbol)
            closes = self.closes.get(symbol, [])
            if row is None or not closes:
                continue
            # Cooldown: no adding to a name traded recently, unless it is
            # a brand-new position.
            if symbol in positions and seq - self.last_trade_bar.get(symbol, -99) < COOLDOWN:
                continue
            price_raw = int(round(closes[-1] * (10 ** int(self.meta[symbol]["price_scale"]))))
            held_value = 0
            if symbol in positions:
                held_value = self.position_value(symbol, positions[symbol][0], price_raw)
            deficit = int(equity * target[symbol]) - held_value
            if deficit < equity * BUY_BAND and symbol in positions:
                continue
            amount = min(deficit, spendable)
            if amount < max(self.min_notional, equity // 200):
                continue
            orders.append(self._order("buy", symbol, amount))
            spendable -= amount
            self.last_trade_bar[symbol] = seq
        return orders[: self.max_orders]

    def _order(self, side, symbol, amount):
        self.order_seq += 1
        order = {
            "side": side,
            "client_id": "pn%d" % self.order_seq,
            "symbol": symbol,
            "max_slippage_bps": BUY_SLIPPAGE_BPS if side == "buy" else SELL_SLIPPAGE_BPS,
        }
        if side == "buy":
            order["notional_quote_units"] = str(int(amount))
        else:
            order["qty"] = str(int(amount))
        return order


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
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
