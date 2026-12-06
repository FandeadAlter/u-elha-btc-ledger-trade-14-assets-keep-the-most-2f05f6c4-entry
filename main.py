"""BTC Ledger bot: trend/momentum on ETH, SOL, RAY quoted in BTC.

Protocol (agent-fun/btc-ledger/v1): one JSON candle per line on stdin,
exactly one JSON decision per line on stdout, flushed immediately.
Prices are integer strings in pBTC per whole unit. Orders fill at the
asset's next candle open with a 0.3% fee; pct is a whole percent
(20..100) of total holdings.

Strategy (deterministic, no fitted parameters beyond round numbers):
- Track an approximate portfolio (cash, quantities, pending orders) so
  sizing and exits know what is actually held. Fills are booked when the
  asset's next candle arrives, at that candle's open.
- Enter only on a confirmed uptrend: fast EMA above slow EMA, price
  above the slow EMA, and 16-step (4h) momentum that is large compared
  with recent per-step volatility, without being overextended.
- Size by volatility (calmer asset, bigger position), cap total
  exposure, hold at most two positions, cool down after every exit,
  and stop opening trades late in the 288-step window.
- Exit the whole position on a trailing stop, a hard stop, or a trend
  break. A portfolio drawdown guard blocks new entries while equity is
  well below its peak, because the score multiplies final BTC by
  (1 - worst drawdown): giving back less matters as much as gaining.
"""
import json
import math
import sys

STEP_MS = 15 * 60_000
FEE_KEEP = 0.997
HOLD = {"action": "hold"}


class Asset:
    __slots__ = ("closes", "ema_fast", "ema_mid", "ema_slow", "qty",
                 "entry", "peak", "pending", "cooldown", "last_t", "steps", "prev_close")

    def __init__(self):
        self.closes = []
        self.ema_fast = self.ema_mid = self.ema_slow = None
        self.qty = 0.0          # units held (approximate)
        self.entry = 0.0        # average entry price, BTC per unit
        self.peak = 0.0         # highest close since entry
        self.pending = None     # (side, pct, t, equity_at_decision, spend)
        self.cooldown = 0       # asset steps to wait before re-entry
        self.last_t = None
        self.steps = 0
        self.prev_close = 0.0


class Bot:
    def __init__(self):
        self.assets = {}
        self.cash = 1.0         # BTC
        self.latest = {}        # asset -> latest close, BTC per unit
        self.equity_peak = 1.0
        self.first_t = None
        self.traded = False  # at least one filled buy (eligibility bar)

    def equity(self):
        return self.cash + sum(a.qty * self.latest.get(name, 0.0)
                               for name, a in self.assets.items())

    def reserved(self):
        return sum(a.pending[4] for a in self.assets.values()
                   if a.pending and a.pending[0] == "buy")

    def book_fill(self, a, t, open_px):
        """Book a pending order if this candle is the very next step."""
        if not a.pending:
            return
        side, pct, decided_t, equity_then, spend = a.pending
        a.pending = None
        if t != decided_t + STEP_MS or open_px <= 0:
            return  # rejected: no candle at the next step
        if side == "buy":
            if spend > self.cash + 1e-12:
                return
            bought = spend * FEE_KEEP / open_px
            total = a.qty + bought
            a.entry = (a.entry * a.qty + open_px * bought) / total if total else open_px
            a.qty = total
            a.peak = open_px
            self.cash -= spend
            self.traded = True
        else:
            if a.qty <= 0:
                return
            # Quantity the replay sells: pct of holdings valued at the
            # decision close, capped at the whole position.
            ref = a.prev_close
            want = equity_then * pct / 100.0 / ref if ref > 0 else a.qty
            sold = min(a.qty, want)
            self.cash += sold * open_px * FEE_KEEP
            a.qty -= sold
            if a.qty <= 1e-15:
                a.qty = 0.0
                a.entry = a.peak = 0.0
                a.cooldown = 8

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        name, t = c.get("asset"), c.get("t")
        raw = [c.get(k) for k in ("open", "close")]
        if not isinstance(name, str) or type(t) is not int:
            return HOLD
        if not all(isinstance(v, str) and v.isascii() and v.isdigit()
                   and 0 < len(v) <= 20 for v in raw):
            return HOLD
        open_px, close_px = (int(v) / 1e12 for v in raw)
        if open_px <= 0 or close_px <= 0:
            return HOLD
        if self.first_t is None:
            self.first_t = t

        a = self.assets.setdefault(name, Asset())
        self.book_fill(a, t, open_px)  # sell sizing refs the previous close
        self.latest[name] = close_px
        a.prev_close = close_px
        a.last_t = t
        a.steps += 1
        if a.cooldown > 0:
            a.cooldown -= 1
        a.closes.append(close_px)
        if len(a.closes) > 96:
            a.closes.pop(0)
        for attr, span in (("ema_fast", 8), ("ema_mid", 16), ("ema_slow", 32)):
            prev = getattr(a, attr)
            k = 2.0 / (span + 1)
            setattr(a, attr, close_px if prev is None else prev + k * (close_px - prev))
        if a.qty > 0:
            a.peak = max(a.peak, close_px)

        equity = self.equity()
        self.equity_peak = max(self.equity_peak, equity)
        drawdown = 1.0 - equity / self.equity_peak if self.equity_peak > 0 else 0.0
        step_index = (t - self.first_t) // STEP_MS  # 0-based within window

        vol = self.volatility(a)
        # ---- exits first -------------------------------------------------
        if a.qty > 0 and not a.pending:
            trail = max(0.012, 3.0 * vol)
            hard = max(0.016, 3.5 * vol)
            trend_break = a.ema_fast < a.ema_mid and close_px < a.ema_mid
            if (close_px < a.peak * (1 - trail)
                    or close_px < a.entry * (1 - hard)
                    or trend_break
                    or drawdown > 0.05):
                a.pending = ("sell", 100, t, equity, 0.0)
                return {"action": "sell", "pct": 100}
            return HOLD

        # ---- entries ------------------------------------------------------
        if a.qty > 0 or a.pending or a.cooldown > 0:
            return HOLD
        if a.steps < 24 or step_index >= 272:      # warm up; no late entries
            return HOLD
        if not self.traded and step_index >= 216:
            # Eligibility needs one filled trade. If the strict signal never
            # fired, take a small 20% position in a mildly rising asset, or
            # any asset by step 256; the usual exits still apply.
            mild = len(a.closes) >= 17 and close_px > a.ema_mid \
                and close_px > a.closes[-17]
            if mild or step_index >= 256:
                free = self.cash - self.reserved()
                if equity > 0 and free / equity >= 0.20:
                    spend = equity * 0.20
                    a.pending = ("buy", 20, t, equity, spend)
                    return {"action": "buy", "pct": 20}
            return HOLD
        if drawdown > 0.035:                        # drawdown guard
            return HOLD
        held = [x for x in self.assets.values() if x.qty > 0 or x.pending]
        if len(held) >= 2:
            return HOLD
        exposure = equity - self.cash + self.reserved()
        if equity <= 0 or exposure / equity > 0.65:
            return HOLD
        if len(a.closes) < 17:
            return HOLD
        momentum = close_px / a.closes[-17] - 1.0   # 16 steps = 4 hours
        # Momentum must clear the fee twice over and stand out from noise.
        if momentum < max(0.012, 3.0 * vol * 4):
            return HOLD
        if not (a.ema_fast > a.ema_slow and close_px > a.ema_slow):
            return HOLD
        if close_px > a.ema_fast * (1 + max(0.02, 4.0 * vol)):
            return HOLD  # overextended: chasing, not following
        # Volatility-aware size: ~0.45% per-step vol -> about 29% of holdings.
        pct = int(round(min(40.0, max(20.0, 0.13 / max(vol, 0.0015)))))
        free = self.cash - self.reserved()
        max_pct = int(free / equity * 100)
        pct = min(pct, max_pct)
        if pct < 20:
            return HOLD
        spend = equity * pct / 100.0
        a.pending = ("buy", pct, t, equity, spend)
        return {"action": "buy", "pct": pct}

    @staticmethod
    def volatility(a):
        closes = a.closes[-33:]
        if len(closes) < 8:
            return 0.004
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return min(0.03, max(0.0008, math.sqrt(var)))


def main():
    bot = Bot()
    out = sys.stdout
    while True:
        raw = sys.stdin.buffer.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
