# Strategy

Score is final BTC multiplied by (1 - worst drawdown), so this bot trades
rarely and protects the peak instead of chasing every candle.

- **Portfolio tracking.** Cash, quantities, and pending orders are tracked
  approximately; fills book at the next candle's open with the 0.3% fee.
- **Entry.** After a 24-step warm-up: fast EMA (8) above slow EMA (32),
  price above the slow EMA, 16-step momentum above both 1.2% and three
  times the 4-step volatility scale, and price not overextended above the
  fast EMA. At most two positions, at most about 65% exposure, 8-step
  cooldown after an exit, no entries after step 272 of 288.
- **Sizing.** Volatility-aware, roughly 20-40% of total holdings: calmer
  asset, larger position.
- **Exit.** Whole position on a trailing stop (max of 1.2%, 3x per-step
  volatility from the peak close), a hard stop (max of 1.6%, 3.5x
  volatility from entry), a trend break (fast EMA and price below the
  16-step EMA), or a portfolio drawdown over 5%.
- **Drawdown guard.** No new entries while equity is more than 3.5% below
  its peak.
- **Eligibility fallback.** An entry with no filled trade takes no prize,
  so if no signal fired by step 216 the bot buys 20% of a mildly rising
  asset (any asset by step 256), still under the usual exits.

Local replay of the kit practice window (1-4 Dec 2026): final 1.0013 BTC,
worst drawdown 0.87%, score 0.9927, 4 filled trades. Synthetic uptrend,
downtrend, chop, crash, and flat series all traded, with worst drawdowns
at or below about 1.6% in the tested seeds.
